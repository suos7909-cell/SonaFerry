from PySide6.QtCore import QThread, Signal, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from .model_store import attach_directory
from .routing import RouteController, WindowsAudio, make_plan
from .domain import user_root
from .model_download import download_model

class ModelDownload(QThread):
    progress=Signal(str)
    bytes_progress=Signal(int,int)
    result=Signal(dict)
    failed=Signal(str)
    def __init__(self,model,client,parent=None):super().__init__(parent);self.model=model;self.client=client
    def run(self):
        try:
            last_percent = -1
            def report(done,total):
                nonlocal last_percent
                percent = done*100//total
                if percent == last_percent:
                    return
                last_percent = percent
                self.bytes_progress.emit(done,total)
                self.progress.emit(f'正在下载 {self.model.name} · {done/1024/1024:.1f}/{total/1024/1024:.1f} MB · {percent}%')
            self.result.emit(download_model(self.model,self.client,report,self.isInterruptionRequested))
        except Exception as error:self.failed.emit(str(error) or '下载中断，再次选择可继续下载')


class ModelScan(QThread):
    result = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, directory, models, parent):
        super().__init__(parent)
        self.directory, self.models = directory, models

    def run(self):
        try:
            def report(i, count, name):
                if self.isInterruptionRequested():
                    raise InterruptedError("模型校验已停止")
                self.progress.emit(f"正在校验 {i + 1}/{count} · {name}")
            result = attach_directory(self.directory, self.models, progress=report)
            self.result.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))


from .audio_setup_ui import AudioSetupDialog
