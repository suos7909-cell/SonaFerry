"""First-run preparation of signed public dependencies, away from audio/UI work."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
                              QProgressBar, QPushButton, QVBoxLayout)

from .account import NoRedirect
from .cloud_security import cloud_origin, verified_tls_context
from .domain import app_root, user_root
from .runtime import resource_configuration, verify_resource_binding

MAX_MANIFEST_BYTES = 16 * 1024 * 1024


def fetch_resource_manifest(*, opener=None):
    from .runtime_download import verify_runtime_manifest
    config, origin = resource_configuration()
    if opener is None:
        opener = urllib.request.build_opener(NoRedirect(),
            urllib.request.HTTPSHandler(context=verified_tls_context()))
    request = urllib.request.Request(config["manifest_url"], headers={"X-Voice-Client": "desktop"})
    try:
        with opener.open(request, timeout=10) as response:
            if response.geturl() != config["manifest_url"]:
                raise ValueError("运行资源服务返回了意外地址")
            raw = response.read(MAX_MANIFEST_BYTES + 1)
        if not 0 < len(raw) <= MAX_MANIFEST_BYTES:
            raise ValueError("运行资源清单过大或为空")
        if config.get("manifest_sha256") and hashlib.sha256(raw).hexdigest() != config["manifest_sha256"]:
            raise ValueError("运行资源清单与当前安装包绑定的哈希不匹配")
        envelope = json.loads(raw)
        verify_resource_binding(envelope, raw=raw)
        verified = verify_runtime_manifest(envelope, expected_origin=origin)
        return envelope, verified, origin
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        raise RuntimeError("暂时无法连接运行资源服务，请检查网络后重试；已下载部分会保留") from None


def default_resource_cache(registry):
    if registry.resource_cache_root is not None:
        return registry.resource_cache_root
    if getattr(sys, "frozen", False):
        # Keep gigabytes off the system disk when the user chose another disk
        # for the installation. The dialog always allows another destination.
        return Path(sys.executable).resolve().parent.parent / "resources-cache"
    return user_root() / "runtime-resources"


def size_text(count):
    return f"{count / 1_000_000_000:.2f} GB" if count >= 1_000_000_000 else f"{count / 1_000_000:.1f} MB"


class ResourcePreparationJob(QThread):
    manifest = Signal(object, object, str)
    progress = Signal(str, str, object, object)
    prepared = Signal()
    failed = Signal(str)

    def __init__(self, registry, mode, cache_root, *, envelope=None, origin=None, parent=None):
        super().__init__(parent)
        self.registry, self.mode = registry, mode
        self.cache_root = Path(cache_root)
        self.envelope, self.origin = envelope, origin

    def run(self):
        try:
            if self.mode == "manifest":
                envelope, verified, origin = fetch_resource_manifest()
                if self.isInterruptionRequested():
                    raise InterruptedError("准备已暂停，下次可继续")
                self.manifest.emit(envelope, verified, origin)
                return
            cancelled = self.isInterruptionRequested
            previous = [None, 0.0]
            def report(bundle_id, phase, done, total):
                stamp = time.monotonic()
                key = (bundle_id, phase)
                if key != previous[0] or done >= total or stamp - previous[1] >= .1:
                    self.progress.emit(bundle_id, phase, done, total)
                    previous[:] = [key, stamp]
            if self.mode == "cache":
                _, origin = resource_configuration()
                envelope = self.registry.resource_envelope
                roots = self.registry.resource_roots
            else:
                from .runtime_download import prepare_runtime_resources
                envelope, origin = self.envelope, self.origin
                roots = prepare_runtime_resources(envelope, self.cache_root, expected_origin=origin,
                    progress=report, cancelled=cancelled)
            self.registry.register_prepared_resources(envelope, roots, self.cache_root,
                expected_origin=origin, progress=report, cancelled=cancelled)
            from .runtime_download import cleanup_completed_archives, verify_runtime_manifest
            # Failure/cancellation never reaches cleanup. The immutable ready
            # directories remain available even if another process holds a ZIP.
            cleanup_completed_archives(verify_runtime_manifest(envelope, expected_origin=origin), self.cache_root)
            self.prepared.emit()
        except Exception as error:
            self.failed.emit(str(error) or "准备暂时中断，请重试")


class ResourcePreparationDialog(QDialog):
    """Download consent includes bytes and destination; pause never enables audio."""
    resources_ready = Signal()

    def __init__(self, registry, parent=None):
        super().__init__(parent)
        self.registry = registry
        self.job = None
        self.envelope = self.verified = self.origin = None
        self.close_when_idle = False
        self.completed = False
        self.setWindowTitle("声域 · 准备本地变声环境")
        self.resize(590, 350)
        self.setModal(True)
        body = QVBoxLayout(self)
        title = QLabel("首次准备本地变声环境")
        title.setStyleSheet("font-size:20px;font-weight:600")
        body.addWidget(title)
        self.details = QLabel("安装包已包含声域独立虚拟麦与两个免费音色。首次使用还需下载显卡运行环境和公共底模。\n"
                              "下载完成后在你的电脑上推理，麦克风声音不会上传。")
        self.details.setWordWrap(True)
        body.addWidget(self.details)
        self.location = QLineEdit(str(default_resource_cache(registry)))
        self.browse = QPushButton("选择磁盘 / 目录")
        self.browse.clicked.connect(self.choose_directory)
        row = QHBoxLayout()
        row.addWidget(self.location, 1)
        row.addWidget(self.browse)
        body.addWidget(QLabel("资源保存位置（可选择其他磁盘）"))
        body.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        body.addWidget(self.bar)
        self.status = QLabel("正在获取并验证资源清单…")
        self.status.setWordWrap(True)
        body.addWidget(self.status)
        buttons = QHBoxLayout()
        self.later = QPushButton("稍后准备")
        self.later.clicked.connect(self.reject)
        self.start = QPushButton("获取资源清单")
        self.start.clicked.connect(self.begin)
        buttons.addStretch()
        buttons.addWidget(self.later)
        buttons.addWidget(self.start)
        body.addLayout(buttons)
        QTimer.singleShot(0, self.check_existing_or_fetch)

    @property
    def busy(self):
        return self.job is not None and self.job.isRunning()

    def choose_directory(self):
        directory = QFileDialog.getExistingDirectory(self, "选择运行资源保存目录", self.location.text())
        if directory:
            self.location.setText(directory)

    def check_existing_or_fetch(self):
        if self.registry.resource_pending:
            self.status.setText("正在校验已下载的运行资源，请稍候；校验完成前不会启动变声。")
            self.start_job("cache")
        else:
            self.start_job("manifest")

    def start_job(self, mode):
        if self.busy:
            return
        cache_root = Path(self.location.text()).expanduser()
        if not cache_root.is_absolute():
            self.status.setText("请选择完整的资源保存路径，例如 E:\\SonaFerry-Resources。")
            return
        self.job = ResourcePreparationJob(self.registry, mode, cache_root,
            envelope=self.envelope, origin=self.origin, parent=self)
        self.job.manifest.connect(self.on_manifest)
        self.job.progress.connect(self.on_progress)
        self.job.prepared.connect(self.on_prepared)
        self.job.failed.connect(self.on_failed)
        self.job.finished.connect(self.on_finished)
        self.start.setEnabled(False)
        self.location.setEnabled(False)
        self.browse.setEnabled(False)
        self.later.setText("暂停并关闭" if mode == "download" else "取消")
        self.bar.setRange(0, 0)
        self.job.start()

    def on_manifest(self, envelope, verified, origin):
        self.envelope, self.verified, self.origin = envelope, verified, origin
        total = sum(bundle.archive_size for bundle in verified.bundles)
        unpacked = sum(bundle.unpacked_size for bundle in verified.bundles)
        self.details.setText("安装包已包含声域独立虚拟麦与两个免费音色。\n"
            f"首次完整资源下载约 {size_text(total)}，解包后约占 {size_text(unpacked)}；"
            "准备过程还需压缩缓存空间，完成注册后会尽可能释放；暂停或失败时保留以便续传。已有资源校验通过后直接复用。\n"
            "本地推理，麦克风声音不会上传。资源下载仅包含运行所需的模型与组件文件。")
        self.status.setText("资源清单签名已验证。请确认保存位置，然后点击“下载并准备”；暂停后可继续。")
        self.start.setText("下载并准备")

    def on_progress(self, bundle_id, phase, done, total):
        names = {"directml": "显卡运行环境", "assets": "公共底模", "worker_vendor": "运行依赖"}
        phases = {"download": "下载", "verify": "校验", "extract": "解包", "ready": "已准备"}
        self.bar.setRange(0, 100)
        self.bar.setValue(min(100, max(0, int(done * 100 // total))) if total else 0)
        self.status.setText(f"{phases.get(phase, '准备')} · {names.get(bundle_id, bundle_id)} · "
                            f"{size_text(done)} / {size_text(total)}\n可暂停，下次继续；完整校验后才能开始变声。")

    def on_prepared(self):
        self.completed = True
        self.bar.setRange(0, 100)
        self.bar.setValue(100)
        self.status.setText("本地变声环境已准备并校验完成，正在重新检测设备。")

    def on_failed(self, message):
        self.status.setText(message + "\n未完整校验的资源不会启用。可重试或更换保存目录。")
        if self.envelope is None:
            self.start.setText("重新获取清单")
        else:
            self.start.setText("继续下载并准备")

    def on_finished(self):
        job, self.job = self.job, None
        if job:
            job.deleteLater()
        self.start.setEnabled(True)
        self.location.setEnabled(True)
        self.browse.setEnabled(True)
        self.later.setText("稍后准备")
        self.later.setEnabled(True)
        if self.bar.maximum() == 0:
            self.bar.setRange(0, 100)
            self.bar.setValue(0)
        if self.completed:
            self.resources_ready.emit()
            self.accept()
        elif self.close_when_idle:
            super().reject()

    def begin(self):
        self.start_job("download" if self.envelope is not None else "manifest")

    def reject(self):
        if self.busy:
            self.close_when_idle = True
            self.job.requestInterruption()
            self.status.setText("正在暂停并保留已下载部分，请稍候…")
            self.later.setEnabled(False)
            return
        super().reject()
