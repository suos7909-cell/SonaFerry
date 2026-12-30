from __future__ import annotations

import json
import codecs
import sys
import time
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .domain import app_root, atomic_json, user_root


class WorkerBridge(QObject):
    PROBE_TIMEOUT_MS = 90_000

    message = Signal(dict)
    failed = Signal(str)
    busy = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = QProcess(self)
        self.process.readyReadStandardOutput.connect(self._stdout)
        self.process.readyReadStandardError.connect(self._stderr)
        self.process.errorOccurred.connect(self._error)
        self.process.finished.connect(self._finished)
        self.component_id = None
        self.pending = []
        self.buffer = ""
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.ready = False
        self.supports_dynamic_monitor = False
        self.supports_speaker_focus = False
        self.replacement = None
        self.exiting = False
        self.state = "idle"
        self.stop_pending = False
        self._cleanup_exit_pending = False
        self.request_command = None
        self.request_started = 0.0
        self.stop_timer = QTimer(self)
        self.stop_timer.setSingleShot(True)
        self.stop_timer.timeout.connect(self._stop_timeout)
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(self._timeout)

    def request(self, component, data):
        if self._cleanup_exit_pending:
            return False
        if data["command"] == "probe" and self.process.state() != QProcess.NotRunning:
            if self.state != "idle" or not self.ready or self.stop_pending or self.replacement is not None:
                # A rejected refresh must not mark a still-running audio stream
                # as failed, enqueue another probe or terminate its process.
                self.message.emit({"event": "error", "message": "请先停止当前操作，再重新检测音频设备"})
                return False
            # The protected bootstrap caches PortAudio's first enumeration.
            # Restart only an idle worker, keeping signed bootstrap/core intact.
            self.replacement = (component, data)
            self.pending.clear()
            self.ready = False
            self.stop_pending = True
            self.state = "probing"
            self.timeout.stop()
            self.stop_timer.stop()
            self.process.kill()
            return
        if self.component_id != component.id and self.process.state() != QProcess.NotRunning:
            self.replacement = (component, data)
            self.process.kill()
            return
        if self.process.state() == QProcess.NotRunning:
            self.component_id = component.id
            self.ready = False
            self.supports_dynamic_monitor = False
            self.supports_speaker_focus = False
            self.buffer = ""
            self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            self.pending = [data]
            self.stop_pending = False
            self.state = "probing" if data["command"] == "probe" else self.state
            root = app_root()
            try:
                self._configure_process(component)
            except (OSError,ValueError,RuntimeError) as error:
                self.pending.clear()
                self.failed.emit(str(error))
                return
            environment = QProcessEnvironment.systemEnvironment()
            if getattr(component, 'source_development', False):
                for name in ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY'):
                    environment.insert(name, '1')
            if getattr(sys, "frozen", False):
                import os
                # Frozen Qt's DLL directory must not leak into the ML worker.
                environment.insert("PATH", os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if not p.startswith(str(root))))
                if os.name == "nt":
                    import ctypes
                    ctypes.windll.kernel32.SetDllDirectoryW(None)
            self.process.setProcessEnvironment(environment)
            self.process.start()
            self._arm_timeout(data["command"])
            self.busy.emit(True)
        elif not self.ready:
            self.pending.append(data)
        else:
            self.send(data)

    def _configure_process(self, component):
        root = app_root()
        from .security_mode import protected_local
        if getattr(component, 'source_development', False):
            if (getattr(sys, 'frozen', False) or protected_local()
                    or component.root.resolve() != root.resolve() or not component.available):
                raise RuntimeError('当前源码运行环境不可用；打包版本不能使用源码工作进程')
            self.process.setProgram(str(component.python))
            self.process.setArguments(['-I', '-B', '-u', str(root / 'src/voice_studio/worker_entry.py'),
                                       '--app-root', str(root)])
            self.process.setWorkingDirectory(str(root))
            return
        if getattr(component, 'packaged_test_worker', False):
            if protected_local() or not (root / 'data/compat-test.json').is_file():
                raise RuntimeError('打包测试进程仅用于独立兼容测试版')
            self.process.setProgram(str(component.python))
            self.process.setArguments(['--app-root', str(root)])
            self.process.setWorkingDirectory(str(component.root))
            return
        if protected_local():
            if not getattr(component, 'resources_verified', True):
                raise RuntimeError('运行资源尚未完整校验，请先完成环境准备')
            import hashlib
            config=json.loads((root/'data/local-runtime.json').read_text(encoding='utf-8'))
            bootstrap=(root/config['bootstrap_path']).resolve()
            for row in config['bootstrap_files']:
                target=bootstrap/row['path']
                if (target.is_symlink() or target.stat().st_nlink!=1
                        or target.stat().st_size!=row['size']
                        or hashlib.sha256(target.read_bytes()).hexdigest()!=row['sha256']):
                    raise RuntimeError('本地启动组件校验失败，请重新安装客户端')
            code='import sys;sys.path.insert(0,'+repr(str(bootstrap))+');from voice_studio.local_entry import main;main()'
            vendor = getattr(component, 'vendor_root', None) or (root/config['vendor_path']).resolve()
            self.process.setProgram(str(component.python))
            arguments = ['-I','-B','-u','-c',code,'--app-root',str(root),
                '--install-root',str(Path(sys.executable).resolve().parent) if getattr(sys,'frozen',False) else str(root),
                '--vendor',str(vendor)]
            if getattr(component, 'resource_config', None) is not None:
                arguments += ['--runtime-config', str(component.resource_config)]
            self.process.setArguments(arguments)
            self.process.setWorkingDirectory(str(component.root))
            return
        external_entry = root / 'worker-support/entry.py'
        if (root / 'data/compat-test.json').is_file() and external_entry.is_file():
            self.process.setProgram(str(component.python))
            self.process.setArguments(['-I','-B','-u',str(external_entry),'--app-root',str(root)])
            self.process.setWorkingDirectory(str(component.root))
            return
        self.process.setProgram(str(component.python))
        packages = root / '.venv/Lib/site-packages'
        self.process.setArguments(['-I', '-B', '-u', str(root / 'src/voice_studio/worker_entry.py'), '--app-root', str(root), '--extra-packages', str(packages) if packages.exists() else ''])
        self.process.setWorkingDirectory(str(component.root))

    def send(self, data):
        if self.process.state() == QProcess.NotRunning:
            self.failed.emit("后台进程未启动，请重新检测设备")
            return False
        if (data.get('command') == 'start' and data.get('speaker_focus', False) is not False
                and not self.supports_speaker_focus):
            self.timeout.stop()
            self.state = 'idle'
            self.busy.emit(False)
            self.failed.emit('所选引擎不支持“只听我说”，已阻止启动。请切回本地新版引擎。')
            return
        packet = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        written = self.process.write(packet)
        if data["command"] in {"probe", "start"}:
            if data["command"] == "start":
                self.state = "loading"
            else:
                self.state = "probing"
            self._arm_timeout(data["command"])
            self.busy.emit(True)
        return written == len(packet)

    def _arm_timeout(self, command):
        if not self.timeout.isActive() or self.request_command != command:
            self.request_command = command
            self.request_started = time.monotonic()
        budget = 150_000 if command == "start" else self.PROBE_TIMEOUT_MS if command == "probe" else 30_000
        elapsed_ms = int((time.monotonic() - self.request_started) * 1000)
        # Startup and the command share one deadline; ready/progress cannot
        # turn a stalled component into an unbounded wait.
        self.timeout.start(max(1, budget - elapsed_ms))

    def stop(self):
        # A refresh awaiting the previous worker's exit is cancellable too.
        self.replacement = None
        if self.process.state() != QProcess.NotRunning:
            loading = self.state != "running"
            self.stop_pending = True
            self.state = "stopping"
            self.pending.clear()
            self.timeout.stop()
            if loading:
                self.process.kill()
            else:
                self.send({"command": "stop"})
                self.stop_timer.start(3000)
        else:
            self.message.emit({"event": "state", "state": "idle"})

    def _stop_timeout(self):
        if self.state == "stopping":
            self.process.kill()

    def _stdout(self):
        self.buffer += self.decoder.decode(bytes(self.process.readAllStandardOutput()))
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if self._cleanup_exit_pending:
                continue
            if (data.get('event') == 'state' and data.get('state') == 'idle'
                    and data.get('cleanup_ok') is False):
                # An unclosed optional stream still owns native resources. The
                # process must exit before another model may open any device.
                self._cleanup_exit_pending = self.stop_pending = True
                self.state = 'stopping'
                self.ready = self.supports_dynamic_monitor = False
                self.supports_speaker_focus = False
                self.pending.clear()
                self.replacement = None
                self.timeout.stop()
                self.stop_timer.stop()
                self.message.emit({'event': 'state', 'state': 'stopping'})
                self.message.emit({'event': 'warning', 'message': '音频设备清理未完成，正在退出旧进程；退出后可重新开启耳返。'})
                self.process.kill()
                continue
            if self.stop_pending and data.get("event") in {"probe", "progress"}:
                continue
            if data.get("event") == "ready":
                self.ready = True
                self.supports_dynamic_monitor = data.get('supports_dynamic_monitor') is True
                self.supports_speaker_focus = data.get('supports_speaker_focus') is True
                for command in self.pending:
                    self.send(command)
                self.pending.clear()
            if data.get("event") == "state":
                if self.stop_pending and data["state"] != "idle":
                    continue
                self.state = data["state"]
                if self.state == "idle":
                    self.stop_pending = False
                    self.stop_timer.stop()
            if data.get("event") == "probe":
                self.state = "idle"
            if data.get("event") in {"probe", "error"} or (data.get("event") == "state" and data.get("state") in {"idle", "running"}):
                self.timeout.stop()
                self.busy.emit(False)
            self.message.emit(data)
            if data.get("event") in {"progress", "state", "error", "health", "performance"}:
                path = user_root() / "diagnostics/events.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists() and path.stat().st_size > 1_000_000:
                    # Keep the immediately preceding segment, not the first
                    # ever rotated log while discarding every newer segment.
                    path.replace(path.with_suffix(".previous.jsonl"))
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(data, ensure_ascii=False) + "\n")

    def _stderr(self):
        content = bytes(self.process.readAllStandardError())
        if content:
            path = user_root() / "diagnostics/worker.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 2_000_000:
                path.unlink()
            with path.open("ab") as stream:
                stream.write(content)

    def _error(self, error):
        if error == QProcess.FailedToStart:
            self.timeout.stop()
            self.stop_timer.stop()
            self.pending.clear()
            self.state = "idle"
            self.failed.emit("无法启动推理组件，请在设置中检查运行环境路径")
            self.busy.emit(False)

    def _finished(self, code, status):
        was_active = self.state in {"probing", "loading", "running"}
        intentional = self.stop_pending
        self.state = "idle"
        self.ready = False
        self.supports_dynamic_monitor = False
        self.supports_speaker_focus = False
        self._cleanup_exit_pending = False
        self.timeout.stop()
        self.stop_timer.stop()
        self.stop_pending = False
        self.pending.clear()
        if self.replacement:
            component, data = self.replacement
            self.replacement = None
            self.request(component, data)
        else:
            self.busy.emit(False)
            self.message.emit({"event": "state", "state": "idle"})
            if was_active and not self.exiting and not intentional:
                self.failed.emit("推理进程已退出，音频已停止。可以重新启动并导出诊断。")

    def _timeout(self):
        diagnostic = {
            "event": "worker_timeout", "command": self.request_command,
            "elapsed_seconds": round(time.monotonic() - self.request_started, 3),
            "ready": self.ready, "state": self.state,
            "component_id": self.component_id, "python": self.process.program(),
            "arguments": self.process.arguments(), "working_directory": self.process.workingDirectory(),
        }
        try:
            atomic_json(user_root() / "diagnostics/worker-timeout.json", diagnostic)
        except OSError:
            pass
        self.stop_pending = True
        self.process.kill()
        self.failed.emit("组件响应超时，已停止后台进程，请重新检测或检查运行环境")

    def close(self):
        self.exiting = True
        self.replacement = None
        if self.process.state() != QProcess.NotRunning:
            self.process.write(b'{"command":"exit"}\n')
            if not self.process.waitForFinished(1500):
                self.process.kill()
                self.process.waitForFinished(1500)
