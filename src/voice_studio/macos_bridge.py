"""Bounded lifetime for the isolated macOS inference process."""
import codecs
import json
from pathlib import Path
import sys
from PySide6.QtCore import QObject, QProcess, QTimer, Signal


class MacBridge(QObject):
    message = Signal(dict)
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = QProcess(self)
        self.process.readyReadStandardOutput.connect(self._read)
        self.process.readyReadStandardError.connect(self._stderr)
        self.process.errorOccurred.connect(self._error)
        self.process.finished.connect(self._finished)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._timeout)
        self.state, self.ready, self.pending = 'idle', False, None
        self.buffer, self.errors = '', ''
        self.decoder = codecs.getincrementaldecoder('utf-8')(errors='strict')
        self.closing = False

    def request(self, command, **data):
        if self.state != 'idle':
            raise RuntimeError('请等待当前操作完成或先停止变声')
        body = dict(command=command, **data)
        self.state = 'loading' if command == 'start' else 'probing'
        self.timer.start(120000 if command == 'start' else 45000)
        if self.process.state() == QProcess.NotRunning:
            self.ready, self.pending = False, body
            self.buffer, self.errors = '', ''
            self.decoder.reset()
            program = sys.executable
            args = ['--mac-worker'] if getattr(sys, 'frozen', False) else [str(Path(__file__).resolve().parents[2] / 'launch_macos.py'), '--mac-worker']
            self.process.setProgram(program)
            self.process.setArguments(args)
            self.process.start()
        else:
            self._send(body)

    def _send(self, body):
        self.process.write((json.dumps(body, ensure_ascii=False) + '\n').encode('utf-8'))

    def _stderr(self):
        self.errors = (self.errors + bytes(self.process.readAllStandardError()).decode('utf-8', 'replace'))[-12000:]

    def _read(self):
        try:
            self.buffer += self.decoder.decode(bytes(self.process.readAllStandardOutput()))
            if len(self.buffer) > 131072:
                raise ValueError('工作进程消息超出限制')
            while '\n' in self.buffer:
                line, self.buffer = self.buffer.split('\n', 1)
                body = json.loads(line)
                if not isinstance(body, dict) or not isinstance(body.get('event'), str):
                    raise ValueError('无效的工作进程消息')
                event = body['event']
                if event == 'ready':
                    self.ready = True
                    if self.pending:
                        pending, self.pending = self.pending, None
                        self._send(pending)
                elif event in ('probe', 'assets'):
                    self.timer.stop()
                    self.state = 'idle'
                    self.message.emit(body)
                elif event == 'state':
                    reported = body.get('state')
                    if reported == 'idle' and body.get('cleanup_ok') is False:
                        self.state = 'stopping'
                        self.failed.emit('音频设备未能完全关闭，正在结束工作进程以释放设备')
                        self.process.kill()
                        continue
                    if self.state == 'stopping' and reported != 'idle':
                        continue
                    self.state = reported
                    if reported in ('idle', 'running'):
                        self.timer.stop()
                    self.message.emit(body)
                elif event == 'error':
                    self.timer.stop()
                    if self.state == 'probing':
                        self.state = 'idle'
                    self.failed.emit(body.get('message', '工作进程失败'))
                elif self.state != 'stopping':
                    self.message.emit(body)
        except (UnicodeError, ValueError, TypeError) as error:
            self.failed.emit(str(error))
            self.process.kill()

    def stop(self):
        self.pending = None
        previous, self.state = self.state, 'stopping'
        if self.process.state() == QProcess.NotRunning:
            self._finished()
        elif not self.ready or previous != 'running':
            self.process.kill()
        else:
            self._send(dict(command='stop'))
            self.timer.start(5000)

    def _timeout(self):
        if self.state != 'stopping':
            self.failed.emit('操作超时，已停止工作进程。请检查资源或重新选择设备')
        self.process.kill()

    def _error(self, error):
        if error == QProcess.FailedToStart:
            self.failed.emit('无法启动 Mac 推理进程')
            self._finished()

    def _finished(self, *_):
        previous = self.state
        self.timer.stop()
        self.state, self.ready, self.pending = 'idle', False, None
        if previous not in ('idle', 'stopping') and not self.closing:
            self.failed.emit('推理进程已退出，请检查诊断后重试')
        self.message.emit(dict(event='state', state='idle'))

    def close(self):
        self.closing = True
        self.timer.stop()
        if self.process.state() != QProcess.NotRunning:
            self._send(dict(command='exit'))
            if not self.process.waitForFinished(1500):
                self.process.kill()
                self.process.waitForFinished(1500)
