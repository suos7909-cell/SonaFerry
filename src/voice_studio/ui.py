from __future__ import annotations

import json
import math
import time
from pathlib import Path
from urllib.parse import urlsplit
import hashlib

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont, QFontDatabase, QIcon, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QShortcut
from PySide6.QtWidgets import QApplication, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSlider, QStackedWidget, QSystemTrayIcon, QTextEdit, QVBoxLayout, QWidget

from .domain import AudioSettings, SettingsStore, TIER_NAMES, PLAN_NAMES, app_root, atomic_json, load_entitlements, read_catalog, require_model, runtime_settings, user_root
from .security_mode import cloud_only,protected_local
from .theme import STYLE
from .hotkeys import GlobalHotkeys
from .audio_setup_ui import AudioSetupDialog, EndpointAliasTask
from .account_ui import AccountPanel
from .responsive_ui import AdaptiveGrid, FlowLayout
from .library_preferences import LibraryPreferences
from .branding import ENGLISH_WORDMARK, PRODUCT_NAME, SLOGAN, WORDMARK, icon_path, mark_path
from .community import SUPPORT_GROUP_NUMBER, SUPPORT_GROUP_URL
from .product_info import installed_version, test_release_notice, SAFETY_SUMMARY
from .acceleration_evidence import execution_caption, execution_detail
from .liquid_widgets import GlassButton, GlassCheckBox, GlassPanel
from .voxmod_audio_descriptor import SINK_KIND as NATIVE_AUDIO_SINK
QCheckBox = GlassCheckBox


def label(text, kind="", wrap=False):
    item = QLabel(text)
    item.setObjectName(kind)
    item.setWordWrap(wrap)
    return item


def button(text, callback=None, kind=""):
    item = GlassButton(text)
    item.setObjectName(kind)
    item.setCursor(Qt.PointingHandCursor)
    item.setMinimumHeight(40)
    if callback:
        item.clicked.connect(callback)
    return item


def card(kind="card", padding=22):
    frame = GlassPanel(kind)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(padding, padding, padding, padding)
    layout.setSpacing(14)
    return frame, layout


def navigation_icon(kind, color='#8d71c0'):
    pixmap = QPixmap(24, 24)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(QPen(QColor(color), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)
    if kind == 0:
        for x, height in [(4, 5), (8, 11), (12, 17), (16, 11), (20, 5)]:
            painter.drawLine(QPointF(x, 12 - height / 2), QPointF(x, 12 + height / 2))
    elif kind == 1:
        for x in (4, 14):
            for y in (4, 14):
                painter.drawRoundedRect(QRectF(x, y, 6, 6), 1, 1)
    elif kind == 2:
        painter.drawPolygon(QPolygonF([QPointF(12, 3), QPointF(21, 12), QPointF(12, 21), QPointF(3, 12)]))
        painter.drawLine(7, 9, 17, 9)
        painter.drawLine(7, 9, 12, 21)
        painter.drawLine(17, 9, 12, 21)
    else:
        painter.drawEllipse(QRectF(5, 5, 14, 14))
        painter.drawEllipse(QRectF(9, 9, 6, 6))
        for index in range(8):
            angle = index * math.pi / 4
            painter.drawLine(QPointF(12 + 7 * math.cos(angle), 12 + 7 * math.sin(angle)), QPointF(12 + 10 * math.cos(angle), 12 + 10 * math.sin(angle)))
    painter.end()
    return QIcon(pixmap)


_AVATAR_CACHE = {}


def avatar_pixmap(filename):
    """Decode each avatar once per process and share it between widgets.

    QPixmap is implicitly shared, so handing the cached instance to several
    VoiceArt widgets costs nothing while avoiding repeated disk reads and
    image decoding on every library re-render.
    """
    if not filename or Path(filename).name != filename:
        return QPixmap()
    cached = _AVATAR_CACHE.get(filename)
    if cached is not None:
        return cached
    path = app_root()/'data/avatars'/filename
    pixmap = QPixmap(str(path)) if path.is_file() else QPixmap()
    if len(_AVATAR_CACHE) > 128:
        _AVATAR_CACHE.clear()
    _AVATAR_CACHE[filename] = pixmap
    return pixmap


class VoiceArt(QWidget):
    def __init__(self, color="#b29aff", symbol="F", parent=None, avatar=None):
        super().__init__(parent)
        self.color, self.symbol = color, symbol
        self.portrait = QPixmap()
        self.set_avatar(avatar)
        self.setMinimumSize(120, 130)

    def set_avatar(self, filename):
        portrait = avatar_pixmap(filename)
        if portrait is not self.portrait:
            self.portrait = portrait
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        if not self.portrait.isNull():
            target=QRectF(self.rect()).adjusted(2,2,-2,-2)
            source=QRectF(self.portrait.rect())
            scale=max(target.width()/source.width(),target.height()/source.height())
            width,height=target.width()/scale,target.height()/scale
            source=QRectF((source.width()-width)/2,max(0,(source.height()-height)*.24),width,height)
            clip=QPainterPath();clip.addRoundedRect(target,18,18);painter.setClipPath(clip)
            painter.drawPixmap(target,self.portrait,source)
            return
        c = QColor(self.color)
        center = QPointF(self.width() / 2, self.height() / 2)
        radius = min(self.width(), self.height()) * 0.34
        painter.setBrush(Qt.NoBrush)
        for i in range(3):
            ring = QColor(c)
            ring.setAlpha(90 - 22 * i)
            painter.setPen(QPen(ring, 1.2))
            painter.drawEllipse(center, radius + i * 11, radius + i * 11)
        gradient = QLinearGradient(center.x() - radius, center.y() - radius, center.x() + radius, center.y() + radius)
        gradient.setColorAt(0, QColor(self.color))
        gradient.setColorAt(1, QColor("#525697"))
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawEllipse(center, radius, radius)
        painter.setPen(QColor("#f0eaff"))
        painter.setFont(QFont("Segoe UI", int(radius * 0.62), QFont.Bold))
        painter.drawText(QRectF(center.x() - radius, center.y() - radius, 2 * radius, 2 * radius), Qt.AlignCenter, self.symbol)
        for angle in [0.4, 2.4, 4.3]:
            point = QPointF(center.x() + (radius + 22) * math.cos(angle), center.y() + (radius + 22) * math.sin(angle))
            painter.setBrush(QColor(self.color))
            painter.drawEllipse(point, 3, 3)


class AudioWave(QWidget):
    def __init__(self):
        super().__init__()
        self.level = 0
        self.running = False
        self.phase = 0
        self.setMinimumHeight(55)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)

    def set_level(self, level, running):
        self.level, self.running = min(level, 1), running
        if running and self.isVisible() and not self.property('reducedMotion') and not self.timer.isActive():
            self.timer.start(70)
        elif not running or self.property('reducedMotion') or not self.isVisible():
            self.timer.stop()
        self.update()

    def tick(self):
        self.phase += 0.18
        self.update()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.set_level(self.level, self.running)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        bars = max(1, self.width() // 8)
        if not bars:
            return
        # Resolve the palette once per frame instead of once per bar.
        from .appearance import colors
        base = QColor(colors(self)['accent'] if self.running else colors(self)['line'])
        pen = Qt.NoPen
        painter.setPen(pen)
        unit = math.pi / bars
        active = self.running and self.level > 0
        amp = self.level * (self.height() - 10)
        mid = self.height() / 2
        alpha_cache = {}
        for i in range(bars):
            if not active:
                height = 3.0
            else:
                wave = abs(math.sin(i * 0.43 + self.phase))
                height = 3 + amp * (0.25 + 0.75 * wave)
            step = int(abs(math.sin(i * unit)) * 8)
            color = alpha_cache.get(step)
            if color is None:
                color = QColor(base)
                color.setAlpha(140 + step * 10)
                alpha_cache[step] = color
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(i * 8, mid - height / 2, 3, height), 1.5, 1.5)


class SliderRow(QWidget):
    def __init__(self, title, minimum, maximum, value, unit="", factor=1, note=""):
        super().__init__()
        self.factor, self.unit = factor, unit
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        top = QHBoxLayout()
        top.addWidget(label(title))
        top.addStretch()
        self.value_label = label("", "muted")
        top.addWidget(self.value_label)
        layout.addLayout(top)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(minimum, maximum)
        self.slider.setValue(round(value * factor))
        self.slider.setAccessibleName(title)
        self.slider.valueChanged.connect(self.refresh)
        layout.addWidget(self.slider)
        if note:
            layout.addWidget(label(note, "muted", True))
        self.refresh()

    def refresh(self):
        value = self.slider.value() / self.factor
        self.value_label.setText(f"{value:g}{self.unit}")

    def value(self):
        return self.slider.value() if self.factor == 1 else self.slider.value() / self.factor

    def set_value(self, value):
        self.slider.setValue(round(value * self.factor))


class ModelActionButton(QPushButton):
    """An ordinary accessible button with a byte-driven progress strip inside it."""

    def __init__(self, text, callback):
        super().__init__(text)
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(callback)
        self.download_bar = QProgressBar(self)
        self.download_bar.setRange(0, 100)
        self.download_bar.setTextVisible(False)
        self.download_bar.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.download_bar.setStyleSheet('QProgressBar { background: #34394f; border: none; border-radius: 2px; } '
                                       'QProgressBar::chunk { background: #b39aff; border-radius: 2px; }')
        self.download_bar.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.download_bar.setGeometry(8, max(0, self.height()-7), max(0, self.width()-16), 3)

    def set_download_state(self, state):
        visible = bool(state and state.get('phase') not in {'complete'})
        self.download_bar.setVisible(visible)
        if not visible:
            self.setAccessibleDescription('')
            return
        total, received = state.get('total', 0), state.get('received', 0)
        percent = min(100, max(0, received*100//total)) if total else 0
        self.download_bar.setValue(percent)
        self.setAccessibleDescription(f'模型下载进度 {percent}%')


class MainWindow(QMainWindow):
    PAGE_NAMES = ["变声工作台", "音色库", "关于软件", "设备与设置"]

    def show(self):
        super().show()
        if hasattr(self, 'web_studio'):
            from .web_studio import present_web_studio
            present_web_studio(self)

    def __init__(self, auto_probe=True):
        super().__init__()
        # Offscreen Qt on Windows does not enumerate system fonts by default.
        # Read existing OS fonts in place; no Windows font is redistributed.
        import os
        font_root = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for filename in ("msyh.ttc", "segoeui.ttf", "seguisym.ttf"):
            path = font_root / filename
            if path.is_file():
                QFontDatabase.addApplicationFont(str(path))
        self.setWindowTitle(PRODUCT_NAME)
        self.resize(1380, 940)
        self.setMinimumSize(1020, 680)
        screen = QApplication.primaryScreen()
        if screen:
            area = screen.availableGeometry()
            self.resize(min(1380, area.width() - 40), min(940, area.height() - 40))
        self.setStyleSheet(STYLE)
        self.cloud = cloud_only()
        self.local = protected_local()
        from .compat_test_profile import attestation_test_active
        self.attestation_test = not self.cloud and attestation_test_active(app_root())
        self.store = SettingsStore()
        self.settings = self.store.load()
        self.audio_sink = None if self.cloud or self.settings.route_mode in ('voicemeeter', 'cable') else self.store.load_audio_sink()
        self.audio_sink_capabilities = set()
        self.independent_capture_endpoints = None
        self.entitlements = load_entitlements(user_root() / "license.json", app_root() / "data/license-public-key.txt")
        if not self.entitlements.feature("advanced_tuning"):
            self.settings.formant, self.settings.index_rate, self.settings.rms_mix_rate = 0, 0, 1
            self.settings.denoise_strength = .75
        self.models = read_catalog()
        self.library_preferences = LibraryPreferences(self.store.root)
        from .domain import NUOMI_ID, QINGZHI_ID
        by_id = {m.id: m for m in self.models}
        selected = by_id.get(self.settings.model_id)
        if selected is None or (selected.id == QINGZHI_ID and not self.entitlements.model(QINGZHI_ID)):
            selected = by_id.get(NUOMI_ID) or by_id["free_male"]
        if not self.cloud and (selected is None or not selected.installed):
            ready = next((m for m in self.models if m.installed and m.id.startswith("rvc_")), None)
            if ready is not None:
                selected = ready
                if not (self.store.root / "settings.json").exists():
                    self.settings.pitch = 10 if ready.gender == "female" else 0
                    if self.store.root.name == 'SonaFerry':
                        self.settings.route_mode = 'cable'
        self.selected = selected
        self.settings.model_id = selected.id
        if self.cloud:
            from .cloud_bridge import CloudBridge
            from .cloud_runtime import CloudRuntimeRegistry
            self.registry = CloudRuntimeRegistry()
            self.bridge = CloudBridge(self)
        else:
            from .bridge import WorkerBridge
            from .runtime import RuntimeRegistry
            self.registry = RuntimeRegistry()
            if not (self.store.root / 'settings.json').exists() and not self.local:
                available = {c.id for c in self.registry.components if c.available}
                if 'cuda13' not in available:
                    self.settings.component = 'auto'
                    if 'cpu' in available and not available.intersection({'cuda11','cuda12','directml'}):
                        from .quality_settings import with_latency
                        self.settings = with_latency(self.settings, 120)
            self.bridge = WorkerBridge(self)
        self.bridge.message.connect(self.on_worker)
        self.bridge.failed.connect(self.on_bridge_failed)
        self.bridge.busy.connect(self.set_busy)
        self.devices = []
        self.accelerators = []
        self.probe_result = {}
        self.available_model_ids = frozenset()
        self.running = False
        self.loading = False
        self.stopping = False
        self.switch_target = None
        self.startup_started = 0.0
        self.startup_message = ""
        self.recording = False
        self.probing = False
        self.syncing = False
        self.logs = []
        self.model_download = None
        self.catalog_job = None
        self.model_download_state = None
        self.resource_dialog = None
        self.support_dialog = None
        self.support_info_dialog = None
        self.support_prompt_after = 0.0
        self.support_prompt_messages = set()
        self.route_check = None
        self.route_checking = False
        self.route_request_id = 0
        self.voicemeeter_kind = 0
        self.endpoint_alias_task = None
        self.preview_playing=False
        self.preview_model_id = None
        self.preview_phase = 'idle'
        self.preview_error = ''
        self.last_run_error = ''
        self.preview_timer=QTimer(self)
        self.preview_timer.setSingleShot(True)
        self.preview_timer.timeout.connect(self.stop_preview)
        self.library_page = 0
        self.parameter_timer = QTimer(self)
        self.parameter_timer.setSingleShot(True)
        self.parameter_timer.timeout.connect(self.commit_parameters)
        self.build()
        from .device_scenes_ui import DeviceScenesPresenter
        self.device_scenes = DeviceScenesPresenter(self)
        from .liquid_ui import upgrade_window
        upgrade_window(self)
        from .xvc_mode import NaturalMode
        self.natural_mode = NaturalMode(self)
        from .ear_return import LibraryEarReturn
        self.library_ear_return = LibraryEarReturn(self)
        from .speaker_focus_ui import SpeakerFocusController
        self.speaker_focus = SpeakerFocusController(self)
        from .personal_ui import PersonalLibrary
        self.personal = PersonalLibrary(self)
        self.startup_timer = QTimer(self)
        self.startup_timer.timeout.connect(self.update_startup_status)
        self.startup_timer.start(500)
        self.apply_entitlements()
        self.refresh_selected()
        self.make_tray()
        self.hotkeys = GlobalHotkeys(self.toggle_start)
        if not self.hotkeys.registered:
            QShortcut(QKeySequence("Ctrl+Alt+V"), self, activated=self.toggle_start)
        QShortcut(QKeySequence("Escape"), self, activated=self.stop)
        self.license_timer = QTimer(self)
        self.license_timer.timeout.connect(self.refresh_license)
        self.license_timer.start(30_000)
        if auto_probe:
            from .web_studio import install_web_studio
            install_web_studio(self)
            QTimer.singleShot(100, self.refresh_endpoint_aliases)
            QTimer.singleShot(150, self.probe)
            QTimer.singleShot(1500, self.account_panel.background_renew)
            QTimer.singleShot(3500, self.account_panel.load_configuration)

    def build(self):
        root = QWidget()
        root.setObjectName("app")
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        sidebar = QWidget()
        sidebar.setObjectName("sidebarContents")
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(19, 30, 19, 22)
        side.setSpacing(12)
        brand = QHBoxLayout()
        logo = label('')
        logo.setPixmap(QPixmap(str(mark_path())).scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        logo.setFixedSize(64, 64)
        logo.setAccessibleName(PRODUCT_NAME + '标识')
        brand.addWidget(logo)
        wordmark = QVBoxLayout()
        wordmark.setSpacing(4)
        wordmark.addWidget(label(WORDMARK, 'brand'))
        wordmark.addWidget(label(ENGLISH_WORDMARK, 'eyebrow'))
        brand.addLayout(wordmark)
        brand.addStretch()
        side.addLayout(brand)
        side.addWidget(label(SLOGAN, 'muted', True))
        side.addSpacing(10)
        side.addWidget(label("创作空间", "muted"))
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav = []
        for i, name in enumerate(self.PAGE_NAMES):
            item = button("  " + name, lambda checked=False, n=i: self.show_page(n), "nav")
            item.setIcon(navigation_icon(i))
            item.setIconSize(QSize(20, 20))
            item.setCheckable(True)
            self.nav_group.addButton(item)
            side.addWidget(item)
            self.nav.append(item)
        self.nav[0].setChecked(True)
        side.addStretch()
        account, a = card(padding=16)
        a.addWidget(label("专属声音空间", "section", True))
        a.addWidget(label("游戏开黑 · 直播互动", "muted"))
        self.account_tier = label("全部可用", "badge")
        a.addWidget(self.account_tier)
        self.account_entry = button('关于软件 →', lambda: self.show_page(2))
        a.addWidget(self.account_entry)
        side.addWidget(account)
        side.addSpacing(8)
        self.support_button = button('获取帮助', self.open_support, 'community')
        self.support_button.setToolTip('音频配置与报错排查协助')
        self.support_group_label = label('本地运行 · 离线可用', 'muted', True)
        self.client_version_label = label('开源版 · 全部功能已解锁', 'muted')
        self.service_version_label = label('服务版本 · 连接后显示', 'muted')
        # Keep the account buttons readable on short displays; the sidebar
        # scrolls instead of compressing its controls below their size hints.
        sidebar.setMinimumHeight(sidebar.sizeHint().height())
        self.sidebar_scroll = QScrollArea()
        self.sidebar_scroll.setWidgetResizable(True)
        self.sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sidebar_scroll.setWidget(sidebar)
        sidebar_pane = QWidget()
        sidebar_pane.setObjectName('sidebar')
        sidebar_pane.setFixedWidth(222)
        sidebar_layout = QVBoxLayout(sidebar_pane)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(0)
        sidebar_layout.addWidget(self.sidebar_scroll, 1)
        support = QWidget()
        support_layout = QVBoxLayout(support)
        support_layout.setContentsMargins(19, 12, 19, 18)
        support_layout.setSpacing(10)
        for item in [self.support_button, self.support_group_label, self.client_version_label,
                     self.service_version_label]:
            support_layout.addWidget(item)
        sidebar_layout.addWidget(support)
        layout.addWidget(sidebar_pane)
        content = QVBoxLayout()
        content.setContentsMargins(30, 27, 30, 18)
        content.setSpacing(22)
        header = FlowLayout(spacing=10)
        header.addWidget(label(SLOGAN, 'eyebrow'))
        self.status_badge = label("尚未检测设备", "badge")
        header.addWidget(self.status_badge)
        self.global_start_button = button('开始变声', self.toggle_start, 'primary')
        self.global_start_button.setEnabled(False)
        header.addWidget(self.global_start_button)
        self.global_stop_button = button("停止变声", self.stop)
        self.global_stop_button.setEnabled(False)
        header.addWidget(self.global_stop_button)
        header.addWidget(button("收起到托盘", self.to_tray, 'quiet'))
        content.addLayout(header)
        notice=test_release_notice()
        if notice:
            self.release_notice=label(notice,'badge',True)
            self.release_notice.setStyleSheet('color:#f4d6a0;background:#342b20;padding:10px;border-radius:8px')
            content.addWidget(self.release_notice)
        self.pages = QStackedWidget()
        for page in [self.build_studio(), self.build_library(), self.build_membership(), self.build_settings()]:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(page)
            self.pages.addWidget(scroll)
        content.addWidget(self.pages, 1)
        footer = QHBoxLayout()
        self.footer_label = label("尚未开始变声 · 语音在本机处理", "muted", True)
        if self.cloud:
            self.footer_label.setText("本机变声 · 全部音色可用")
        footer.addWidget(self.footer_label, 1)
        footer.addWidget(label("Ctrl + Alt + V  开始 / 停止     Esc  应用内停止", "muted", True))
        content.addLayout(footer)
        layout.addLayout(content, 1)

    def heading(self, title, description):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(label(title, "title", True))
        layout.addWidget(label(description, "muted", True))
        return widget

    def build_studio(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(20)
        layout.addWidget(self.heading("把声音，变成你的风格。", "选一个音色，连接麦克风，让下一次开黑和直播更有个性。"))
        layout.addWidget(label("本地实时变声 · 全部音色与功能直接可用", 'muted', True))
        columns = AdaptiveGrid([(870, 2)], spacing=20, stretches=[5, 3])
        left, right = QVBoxLayout(), QVBoxLayout()
        left.setSpacing(18)
        right.setSpacing(18)
        hero, hero_layout = card("hero")
        hero_layout.addWidget(label("当前音色 / CURRENT VOICE", "eyebrow"))
        hero_row = QHBoxLayout()
        self.hero_art = VoiceArt()
        self.hero_art.setFixedSize(155, 155)
        hero_row.addWidget(self.hero_art)
        text = QVBoxLayout()
        self.hero_name = label("女声体验", "title", True)
        self.hero_description = label("", "muted", True)
        self.hero_badge = label("全部可用", "badge")
        text.addWidget(self.hero_badge, 0, Qt.AlignLeft)
        text.addWidget(self.hero_name)
        text.addWidget(self.hero_description)
        text.addWidget(button("切换音色  →", lambda: self.show_page(1)), 0, Qt.AlignLeft)
        hero_row.addLayout(text, 1)
        hero_layout.addLayout(hero_row)
        left.addWidget(hero)
        tuning, tune = card()
        tuning_header = QHBoxLayout()
        tuning_header.addWidget(label("声音控制", "section"))
        tuning_header.addStretch()
        tuning_header.addWidget(button("重置", self.reset_tuning))
        tune.addLayout(tuning_header)
        self.pitch = SliderRow("音调", -12, 12, self.settings.pitch, " 半音")
        self.formant = SliderRow("音色厚度 · 进阶", -60, 60, self.settings.formant, factor=10)
        self.rms_mix = SliderRow('响度融合 · 进阶', 0, 100, self.settings.rms_mix_rate, factor=100)
        self.rms_mix.setToolTip('0：更贴近麦克风的响度起伏；1：保留模型响度。采用平滑且有上限的补偿，避免放大轻声底噪。')
        self.output_gain = SliderRow('输出音量', -180, 60, self.settings.output_gain_db, ' dB', factor=10)
        self.output_gain.setToolTip('调节送入变声线路、耳机监听和内录的音量；实时平滑调整，并经过输出过载保护。')
        self.output_gain.setVisible(not (self.cloud or self.local))
        self.denoise_strength = SliderRow('降噪强度', 0, 100, self.settings.denoise_strength*100, ' %')
        self.denoise_strength.setToolTip('推荐 75%；低强度保留更多环境声，高强度抑制更多杂音。不能保证隔离所有背景人声。')
        tune.addWidget(self.pitch)
        tune.addWidget(self.formant)
        self.index_rate = SliderRow("RVC 检索比例", 0, 100, self.settings.index_rate, factor=100)
        tune.addWidget(self.index_rate)
        tune.addWidget(self.rms_mix)
        tune.addWidget(self.output_gain)
        tune.addWidget(self.denoise_strength)
        self.pitch_protection = QComboBox()
        self.pitch_protection.setAccessibleName('音高保护')
        for title, value in [('音高保护 · 关闭／唱歌', 'off'), ('音高保护 · 自然讲话', 'natural'), ('音高保护 · 较强限制', 'strong')]:
            self.pitch_protection.addItem(title, value)
        self.pitch_protection.setCurrentIndex(max(0, self.pitch_protection.findData(self.settings.pitch_protection)))
        self.pitch_protection.setToolTip('平滑限制过高的合成音高，保留清音与正常语调；高音和唱歌建议关闭。停止变声后调整。')
        self.tail_protection = QCheckBox('保护轻声与尾音')
        self.tail_protection.setChecked(self.settings.tail_protection)
        self.tail_protection.setToolTip('延长普通输入门限的尾音保持，保留低置信度语音；不会分离背景中的其他人声。停止变声后调整。')
        for control in (self.pitch_protection, self.tail_protection):
            control.setVisible(not (self.cloud or self.local))
            tune.addWidget(control)
        self.content_context = QComboBox()
        self.content_context.setAccessibleName('咬字清晰度')
        self.content_context.addItem('短上下文 · 0.5 秒', .5)
        self.content_context.addItem('均衡 · 1 秒', 1.)
        self.content_context.addItem('清晰优先 · 1.5 秒（推荐）', 1.5)
        self.select_content_context(self.settings.extra_time)
        self.content_context.setToolTip('清晰优先保留更多历史声音，帮助模型辨认字音；需要更多算力。'
            '启动时会自动测速，可能增大处理块。停止变声后切换。')
        self.content_context.setVisible(not (self.cloud or self.local))
        tune.addWidget(self.content_context)
        noise = FlowLayout()
        self.input_noise = QCheckBox("麦克风降噪")
        self.output_noise = QCheckBox("变声后降噪")
        self.input_noise.setToolTip("云端 RNNoise 人声降噪，建议开启；抑制风扇、底噪和键盘噪声。" if self.cloud else "本地 RNNoise 人声降噪，建议开启；抑制风扇、底噪和键盘噪声。")
        self.output_noise.setToolTip("再次过滤模型输出，会改变音色；通常只开启麦克风降噪即可。")
        self.input_noise.setChecked(self.settings.input_denoise)
        self.output_noise.setChecked(self.settings.output_denoise)
        noise.addWidget(self.input_noise)
        noise.addWidget(self.output_noise)
        tune.addLayout(noise)
        self.denoise_hint = label('推荐 75% · 需开启麦克风降噪后生效；可在变声中直接调整。', 'muted', True)
        tune.addWidget(self.denoise_hint)
        self.noise_rack_panel = None
        if not self.cloud and not protected_local() and (
                (app_root() / 'data/compat-test.json').is_file() or
                (app_root() / 'data/starter-voices.json').is_file()):
            from .noise_rack_ui import NoiseRackPanel
            self.noise_rack_panel = NoiseRackPanel(user_root(), self.settings.input_key)
            self.noise_rack_panel.changed.connect(self.change_noise_rack)
            self.noise_rack_panel.calibrate.connect(self.calibrate_noise_rack)
            tune.addWidget(self.noise_rack_panel)
        presets = QHBoxLayout()
        self.profile = QComboBox()
        from .quality_settings import LATENCY_PROFILES
        for ms, name, _, _, hint in LATENCY_PROFILES:
            self.profile.addItem(f'{name} · {ms} ms', ms/1000)
            self.profile.setItemData(self.profile.count()-1, hint, Qt.ToolTipRole)
        self.profile.setToolTip("启动时根据负载自动调整音频块。实际通话延迟还受设备和缓冲影响。")
        self.hum_filter = QComboBox()
        self.hum_filter.setAccessibleName('除电流声')
        for label_text, mode in [('自动识别 50 / 60 Hz','auto'), ('50 Hz · 中国等地区','50'),
                                 ('60 Hz · 北美等地区','60'), ('关闭','off')]:
            self.hum_filter.addItem(label_text, mode)
        self.hum_filter.setCurrentIndex(self.hum_filter.findData(self.settings.hum_filter))
        tune.addWidget(self.hum_filter)
        nearest = min(range(self.profile.count()), key=lambda i: abs(self.profile.itemData(i) - self.settings.block_time))
        self.profile.setCurrentIndex(nearest)
        presets.addWidget(self.profile, 1)
        presets.addWidget(button("保存预设", self.save_preset))
        tune.addLayout(presets)
        left.addWidget(tuning)
        wave_card, wave_layout = card(padding=18)
        wave_row = FlowLayout()
        wave_row.addWidget(label("声音活动"))
        self.infer_label = label("推理耗时 —", "muted")
        wave_row.addWidget(self.infer_label)
        wave_layout.addLayout(wave_row)
        self.wave = AudioWave()
        wave_layout.addWidget(self.wave)
        self.health_label = label("开始变声后显示实际音量与缓冲状态", "muted", True)
        wave_layout.addWidget(self.health_label)
        self.level_label = label('输出过载保护 · 等待变声', 'muted', True)
        self.level_label.setVisible(not (self.cloud or self.local))
        wave_layout.addWidget(self.level_label)
        left.addWidget(wave_card)
        route, routing = card()
        route_header = QHBoxLayout()
        route_header.addWidget(label("音频连接", "section"))
        route_header.addStretch()
        self.refresh_button = button("刷新", self.probe)
        route_header.addWidget(self.refresh_button)
        routing.addLayout(route_header)
        self.route_mode = QComboBox()
        self.route_mode.addItem('VB-CABLE · 单线路（推荐）', 'cable')
        self.route_mode.addItem('Voicemeeter · 已安装的混音器', 'voicemeeter')
        self.route_mode.addItem('声域独立声卡', 'independent')
        self.route_mode.addItem('声域虚拟麦 · 兼容模式', 'dubbing_compat')
        self.route_mode.setCurrentIndex(max(0, self.route_mode.findData(self.settings.route_mode)))
        self.route_mode.setToolTip('停止变声后可切换方案。切换会清除旧线路和输出选择，请重新配置。')
        self.route_mode_label = label('音频方案', 'muted')
        routing.addWidget(self.route_mode_label)
        routing.addWidget(self.route_mode)
        self.route_mode_label.setVisible(not self.cloud)
        self.route_mode.setVisible(not self.cloud)
        self.hostapi = QComboBox()
        self.mic = QComboBox()
        self.output = QComboBox()
        self.output_route = QComboBox()
        self.output_route.addItem('本机耳机试听（不传入游戏）', None)
        self.monitor = QComboBox()
        self.hostapi.setToolTip('这是 Windows 音频引擎，不是声卡名称。声域内置虚拟声卡使用 Windows WASAPI；游戏 / OBS 的麦克风请选择“声域虚拟麦”。')
        self.mic.setToolTip('选择 USB、耳机或其他实体麦克风作为原声输入；“声域虚拟麦”是游戏接收变声的设备。')
        for title, combo in [("音频引擎（推荐 Windows WASAPI）", self.hostapi), ("① 实体麦克风 · 原声输入", self.mic), ('② 声域内置虚拟声卡 · 游戏 / OBS 收音', self.output_route), ("本机试听耳机", self.output), ("③ 耳机监听（可选）", self.monitor)]:
            heading = label(title, "muted")
            if combo is self.output_route:
                self.output_route_label = heading
            elif combo is self.hostapi:
                self.hostapi_label = heading
            elif combo is self.output:
                self.output_label = heading
            routing.addWidget(heading)
            combo.setMinimumWidth(245)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(18)
            routing.addWidget(combo)
            if combo is self.mic:
                self.input_identity_hint = label("", "muted", True)
                self.input_identity_hint.hide()
                routing.addWidget(self.input_identity_hint)
        self.audio_advanced_toggle = QCheckBox('高级音频设置与线路诊断')
        self.audio_advanced_toggle.toggled.connect(self.show_advanced_audio_settings)
        routing.addWidget(self.audio_advanced_toggle)
        self.route_diagnostic = label('', 'muted', True)
        self.route_diagnostic.hide()
        routing.addWidget(self.route_diagnostic)
        self.hostapi_label.hide()
        self.hostapi.hide()
        self.recommended_audio_button = button('切换到推荐 WASAPI 模式', self.use_recommended_audio_mode)
        self.recommended_audio_button.hide()
        routing.addWidget(self.recommended_audio_button)
        self.virtual_hint = label("等待检测虚拟声卡", "muted", True)
        self.virtual_hint.setTextInteractionFlags(Qt.TextSelectableByMouse)
        routing.addWidget(self.virtual_hint)
        self.copy_obs_input_button = button('复制 OBS 麦克风名称', self.copy_obs_input_name)
        self.copy_obs_input_button.setEnabled(False)
        routing.addWidget(self.copy_obs_input_button)
        self.endpoint_alias_note = label('', 'muted', True)
        self.endpoint_alias_note.hide()
        routing.addWidget(self.endpoint_alias_note)
        self.endpoint_alias_retry = button('重试兼容声卡显示名', self.refresh_endpoint_aliases)
        self.endpoint_alias_retry.hide()
        routing.addWidget(self.endpoint_alias_retry)
        self.auto_route_button = button("一键配置电脑音频", self.show_audio_setup, "primary")
        routing.addWidget(self.auto_route_button)
        routing.addWidget(button("查看游戏 / OBS 接入说明", self.show_routing_guide))
        routing.addSpacing(4)
        routing.addWidget(label("输出电平", "muted"))
        self.output_meter = QProgressBar()
        self.output_meter.setRange(0, 100)
        self.output_meter.setValue(0)
        self.output_meter.setTextVisible(False)
        routing.addWidget(self.output_meter)
        right.addWidget(route)
        action, actions = card()
        actions.addWidget(label("准备好发声了吗？", "section"))
        self.start_button = button("开始变声", self.toggle_start, "primary")
        self.start_button.setMinimumHeight(51)
        actions.addWidget(self.start_button)
        self.stop_button = button("停止变声", self.stop)
        self.stop_button.setMinimumHeight(43)
        self.stop_button.setEnabled(False)
        actions.addWidget(self.stop_button)
        self.record_button = button("开启耳返", self.toggle_ear_return)
        actions.addWidget(self.record_button)
        self.action_note = label("请选择音频设备，音色准备完成后即可开始。", "muted", True)
        actions.addWidget(self.action_note)
        right.addWidget(action)
        right.addStretch()
        left_widget, right_widget = QWidget(), QWidget()
        left.setContentsMargins(0, 0, 0, 0)
        right.setContentsMargins(0, 0, 0, 0)
        left_widget.setLayout(left)
        right_widget.setLayout(right)
        columns.set_widgets([left_widget, right_widget])
        layout.addWidget(columns)
        layout.addStretch()
        for item in [self.pitch.slider, self.formant.slider, self.index_rate.slider, self.rms_mix.slider, self.output_gain.slider, self.denoise_strength.slider]:
            item.valueChanged.connect(self.schedule_parameters)
        for item in [self.input_noise, self.output_noise]:
            item.toggled.connect(self.schedule_parameters)
        self.profile.currentIndexChanged.connect(self.apply_latency_profile)
        self.hum_filter.currentIndexChanged.connect(self.apply_hum_filter)
        self.pitch_protection.currentIndexChanged.connect(self.schedule_parameters)
        self.content_context.currentIndexChanged.connect(self.schedule_parameters)
        self.tail_protection.toggled.connect(self.schedule_parameters)
        self.hostapi.currentIndexChanged.connect(self.populate_devices)
        self.route_mode.currentIndexChanged.connect(self.change_route_mode)
        for combo in [self.mic, self.output, self.monitor, self.output_route]:
            combo.currentIndexChanged.connect(self.save_device_selection)
        return page

    def build_library(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(14)
        layout.addWidget(self.heading("找到你的下一种声音。", "全部音色可用，选择后即可变声。"))
        toolbar = QHBoxLayout()
        from PySide6.QtWidgets import QLineEdit
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索音色、声音风格或我的备注")
        self.search.textChanged.connect(self.filter_library_debounced)
        toolbar.addWidget(self.search, 1)
        self.library_filter = QComboBox()
        for title, value in [("全部音色", "all"), ("可使用", "owned"), ("男声", "male"), ("女声", "female")]:
            self.library_filter.addItem(title, value)
        self.library_filter.currentIndexChanged.connect(self.filter_library)
        toolbar.addWidget(self.library_filter)
        self.import_folder_button = button("导入模型文件", self.import_model_folder, 'quiet')
        toolbar.addWidget(self.import_folder_button)
        layout.addLayout(toolbar)
        collections = FlowLayout()
        self.library_collection = 'all'
        self.collection_buttons = {}
        self.collection_group = QButtonGroup(self)
        for title, value in [('全部音色', 'all'), ('本机可用', 'downloaded'), ('我的收藏', 'favorites')]:
            item = button(title, lambda checked=False, v=value: self.change_collection(v), 'chip')
            item.setCheckable(True)
            item.setChecked(value == 'all')
            self.collection_group.addButton(item)
            self.collection_buttons[value] = item
            collections.addWidget(item)
        self.collection_buttons['downloaded'].setVisible(not self.cloud)
        layout.addLayout(collections)
        actions = collections
        self.catalog_sync_button = button('同步音色目录', self.sync_model_catalog, 'secondary')
        self.catalog_sync_button.setEnabled(not self.cloud)
        actions.addWidget(self.catalog_sync_button)
        self.download_cancel_button=button('暂停下载',self.pause_download)
        if self.cloud:
            self.download_cancel_button.setText('无需下载模型')
        self.download_cancel_button.setEnabled(False)
        actions.addWidget(self.download_cancel_button)
        actions.addWidget(button('停止试听',self.stop_preview, 'quiet'))
        audition = QHBoxLayout()
        audition.addWidget(label('试听输出'))
        self.preview_output = QComboBox()
        self.preview_output.addItem('请选择耳机 / 音箱（不会送入 CABLE）', '')
        self.preview_output.setMinimumWidth(240)
        self.preview_output.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.preview_output.setMinimumContentsLength(16)
        self.preview_output.setToolTip('音色试听独立于变声线路，不更改 Windows 默认设备或 CABLE 配置。')
        self.preview_output.currentIndexChanged.connect(self.save_preview_output)
        audition.addWidget(self.preview_output, 1)
        audition.addWidget(button('刷新试听设备', self.refresh_preview_outputs))
        layout.addLayout(audition)
        self.catalog_status = label('音色目录可同步；断网时保留本地缓存与已安装音色。', 'muted', True)
        layout.addWidget(self.catalog_status)
        self.model_status = label("试听示例不改变当前音色。收藏与私人备注只保存在本机。", "muted", True)
        if self.cloud:
            self.model_status.setText("音色在受控云端运行；本机只保留公开试听和头像。请先检测服务可用音色。")
        layout.addWidget(self.model_status)
        self.library_cards = AdaptiveGrid([(590, 2), (900, 3)], spacing=20)
        self.library_grid = self.library_cards.grid
        self.model_cards = []
        layout.addWidget(self.library_cards)
        self.library_empty = label("没有符合条件的音色", "muted")
        self.library_empty.hide()
        layout.addWidget(self.library_empty)
        paging = QHBoxLayout()
        self.library_previous = button("上一页", lambda: self.change_library_page(-1))
        self.library_next = button("下一页", lambda: self.change_library_page(1))
        self.library_page_label = label("", "muted")
        paging.addWidget(self.library_previous)
        paging.addWidget(self.library_page_label, 1, Qt.AlignCenter)
        paging.addWidget(self.library_next)
        layout.addLayout(paging)
        note, notes = card("hero")
        notes.addWidget(label("选择你的云端声音" if self.cloud else "你的模型库正在搭建", "section"))
        notes.addWidget(label("全部音色在云端已就绪，直接选择即可。" if self.cloud else "随包音色直接可用；其余音色可用本机 .pth 文件导入。", "muted", True))
        notes.addWidget(button("了解模型与开源版说明  →", lambda: self.show_page(2)), 0, Qt.AlignLeft)
        layout.addWidget(note)
        layout.addStretch()
        self.render_library()
        return page

    def build_membership(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(22)
        layout.addWidget(self.heading("全部公开，直接可用。", "打开软件即可使用全部音色与全部功能。"))

        # The account panel is still constructed because other views read its
        # attributes, but in the open-source build it is never displayed and it
        # never touches the network.
        self.account_panel = AccountPanel(self)
        self.account_panel.updated.connect(self.refresh_license)
        self.account_panel.configured.connect(self.configure_site)
        self.account_panel.setVisible(False)
        layout.addWidget(self.account_panel)
        self.plan_buttons = {}

        banner, body = card("hero", padding=20)
        body.setSpacing(10)
        body.addWidget(label("OPEN SOURCE", "eyebrow"))
        body.addWidget(label("所有音色、所有功能，对所有人开放", "section", True))
        body.addWidget(label("打开即用：不联网校验，音色与功能全部开放。", "muted", True))
        for line in ["音色库全部音色可用，不区分等级",
                     "高级调音、个人预设、处理后录音全部开放",
                     "不收集使用者身份信息，不发起远程校验",
                     "变声在本机显卡运行，语音不上传服务器"]:
            body.addWidget(label("·  " + line, "", True))
        self.license_status = label(self.entitlements.message, "muted", True)
        body.addWidget(self.license_status)
        layout.addWidget(banner)

        matrix, body = card()
        body.addWidget(label("能力一览", "section"))
        grid = QGridLayout()
        grid.setVerticalSpacing(15)
        for c, value in enumerate(["能力", "状态"]):
            grid.addWidget(label(value, "muted"), 0, c)
        for r, text in enumerate(["全部音色", "实时变声与音调", "降噪与设备选择", "高级音色参数", "个人参数预设", "处理后声音录音"], 1):
            grid.addWidget(label(text, "", True), r, 0)
            grid.addWidget(label("可用", "success", True), r, 1)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 1)
        body.addLayout(grid)
        body.addWidget(label("本软件源码完全公开，可自行构建、改动与再分发。", "muted", True))
        layout.addWidget(matrix)
        layout.addStretch()
        return page


    def build_settings(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(22)
        layout.addWidget(self.heading("让每一次连接，都更顺畅。", "管理加密云端连接、音频设备和运行诊断。" if self.cloud else "在一个界面里管理显卡加速、音频设备和运行诊断。"))
        acceleration, body = card()
        top = QHBoxLayout()
        top.addWidget(label("云端连接与处理" if self.cloud else "显卡与推理组件", "section"))
        top.addStretch()
        top.addWidget(button("重新检测", self.probe))
        body.addLayout(top)
        self.component_choice = QComboBox()
        choices = [("加密云端 · 由服务端管理", "auto")] if self.cloud else [("自动选择", "auto"), ("CPU", "cpu"), ("通用显卡 · NVIDIA / AMD / Intel · DirectML", "directml"), ("NVIDIA · CUDA 11", "cuda11"), ("NVIDIA · CUDA 12", "cuda12"), ("NVIDIA · CUDA 13", "cuda13")]
        for title, value in choices:
            self.component_choice.addItem(title, value)
        self.component_choice.setCurrentIndex(max(0, self.component_choice.findData(self.settings.component)))
        self.refresh_component_choices()
        body.addWidget(self.component_choice)
        self.device_choice = QComboBox()
        self.device_choice.addItem("自动选择设备", -1)
        body.addWidget(self.device_choice)
        self.gpu_label = label("等待检测音频设备与云端服务" if self.cloud else "等待检测显卡", "muted", True)
        body.addWidget(self.gpu_label)
        self.execution_status = label('尚未开始变声，未核对实际推理后端。', 'muted', True)
        self.execution_status.setVisible(not self.cloud)
        body.addWidget(self.execution_status)
        self.gpu_activity_diagnostics = QCheckBox('采集本进程 GPU 活动诊断（约 2 秒采样）')
        self.gpu_activity_diagnostics.setToolTip('可选诊断。仅后台读取当前变声进程的 Windows GPU Engine 计数器；不保存语音。计数器不可用时显示未知，不影响变声。')
        self.gpu_activity_diagnostics.setVisible(not (self.cloud or self.local))
        body.addWidget(self.gpu_activity_diagnostics)
        self.runtime_labels = {}
        self.configure_buttons = []
        components = self.registry.components or ([self.registry.select()] if self.cloud else [])
        for comp in components:
            row = QHBoxLayout()
            row.addWidget(label(comp.name, wrap=True), 1)
            status = label("等待服务检测" if self.cloud else "已准备" if comp.available else "未准备", "muted" if self.cloud else "success" if comp.available else "muted")
            self.runtime_labels[comp.id] = status
            row.addWidget(status)
            item = button("由云端管理" if self.cloud else "定位组件", lambda checked=False, c=comp.id: self.locate_component(c))
            if self.cloud:
                item.setEnabled(False)
            self.configure_buttons.append(item)
            row.addWidget(item)
            body.addLayout(row)
        body.addWidget(label("本机无需显卡推理组件。音色模型与算法保留在受控服务器；网络不可用时云端变声会停止。" if self.cloud else
            "轻量安装包首次使用需下载显卡环境与公共底模，可选择其他磁盘，支持暂停和续传。语音在本机处理。" if getattr(self.registry, 'online_resources', False) else
            "完整安装包包含 DirectML 通用显卡加速和 CPU 环境。CUDA 专用环境需另行准备，未准备的选项不可选；自动选择会使用当前可用组件。", "muted", True))
        if not self.cloud and getattr(self.registry, 'online_resources', False):
            body.addWidget(button("下载 / 修复运行资源", self.prepare_runtime_resources), 0, Qt.AlignLeft)
        assets_button = button("无需公共底模" if self.cloud else "定位公共底模目录", self.locate_assets)
        if self.cloud:
            assets_button.setEnabled(False)
        self.configure_buttons.append(assets_button)
        body.addWidget(assets_button, 0, Qt.AlignLeft)
        layout.addWidget(acceleration)
        presets_card, presets_body = card()
        presets_body.addWidget(label("个人预设", "section"))
        preset_row = QHBoxLayout()
        self.preset_choice = QComboBox()
        self.refresh_presets()
        preset_row.addWidget(self.preset_choice, 1)
        preset_row.addWidget(button("应用预设", self.apply_preset))
        presets_body.addLayout(preset_row)
        presets_body.addWidget(label('预设应用音色与调音参数，保留当前音频方案、麦克风和耳机选择。应用前请停止变声。', 'muted', True))
        layout.addWidget(presets_card)
        diagnostics, d = card()
        diag_row = QHBoxLayout()
        diag_row.addWidget(label("运行诊断", "section"))
        diag_row.addStretch()
        diag_row.addWidget(button("导出诊断", self.export_diagnostics))
        d.addLayout(diag_row)
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(130)
        self.log_view.setPlaceholderText("设备检测和运行状态会显示在这里。")
        d.addWidget(self.log_view)
        d.addWidget(label("开始变声后，必要的麦克风音频经加密连接发送到服务器处理，默认不保存原始语音。诊断导出不包含原始语音或个人信息。" if self.cloud else "语音在本机处理。诊断导出由你主动操作，不包含原始语音或个人信息。", "muted", True))
        layout.addWidget(diagnostics)
        layout.addStretch()
        self.component_choice.currentIndexChanged.connect(self.component_changed)
        self.device_choice.currentIndexChanged.connect(self.save_device_selection)
        return page

    def show_page(self, index):
        self.pages.setCurrentIndex(index)
        self.nav[index].setChecked(True)
        from .liquid_ui import update_page
        update_page(self, index)
        if index == 3 and hasattr(self, 'device_scenes') and not self.device_scenes.state['loaded'] and self.device_scenes._idle():
            self.device_scenes.dispatch({'operation': 'refresh'})

    def select_model(self, model):
        self.stop_preview()
        if not self.entitlements.model(model.id):
            self.show_page(2)
            return
        if self.cloud and not self.model_ready(model):
            self.model_status.setText("此音色尚未在云端准备，请检测服务或选择已准备的音色。")
            self.show_page(1)
            return
        if self.running or self.loading or self.stopping or self.route_checking:
            if model.id != self.selected.id:
                self.switch_target = model
                self.stop()
                self.show_error("正在停止当前音色，随后切换到“" + model.name + "”；切换后点击开始变声。")
            self.show_page(0)
            return
        if self.probing or self.resource_dialog is not None or self.device_scenes.state['busy']:
            raise ValueError('请等待设备检测或资源准备完成，再切换音色。')
        changed = self.selected.id != model.id
        self.selected = model
        self.settings.model_id = model.id
        if getattr(self, 'natural_mode', None) and (self.natural_mode.selected or model.version == 'xvc'):
            self.natural_mode.choose('natural' if model.version == 'xvc' else 'library')
        if not self.has_voice_index():
            self.settings.index_rate = 0
        elif changed:
            self.settings.index_rate = .35
        self.index_rate.set_value(self.settings.index_rate)
        self.store.save(self.settings)
        self.refresh_selected()
        if self.cloud:
            self.show_page(0)
        elif not model.installed:
            self.show_page(1)
            self.download_selected(model)
        else:self.show_page(0)

    def model_ready(self, model):
        return model.id in self.available_model_ids if self.cloud else model.installed

    def model_action_text(self, model):
        if not self.entitlements.model(model.id):
            return "选择此音色"
        if self.cloud:
            return "选择此音色" if self.model_ready(model) else "云端待准备"
        state = self.model_download_state
        if state and state['id'] == model.id and not model.installed:
            phase = state['phase']
            percent = min(100, state['received']*100//state['total']) if state['total'] else 0
            if phase == 'connecting':
                return '正在连接下载…'
            if phase == 'downloading':
                return f'下载中 · {percent}%'
            if phase == 'verifying':
                return '正在校验 · 100%'
            if phase == 'paused':
                return f'继续下载 · {percent}%'
            if phase == 'failed':
                return f'重试下载 · {percent}%'
        return "选择此音色" if model.installed else "下载并选择"

    def refresh_model_action(self, model, action):
        action.setText(self.model_action_text(model))
        kind = 'primary' if self.entitlements.model(model.id) else 'secondary'
        if action.objectName() != kind:
            action.setObjectName(kind)
            action.style().unpolish(action)
            action.style().polish(action)
        state = self.model_download_state
        state = state if state and state['id'] == model.id and not model.installed else None
        action.set_download_state(state)
        downloading = bool(state and state['phase'] in {'connecting', 'downloading', 'verifying'})
        action.setEnabled(not downloading and (not self.cloud or not self.entitlements.model(model.id) or self.model_ready(model)))

    def refresh_selected(self):
        self.apply_entitlements()
        self.hero_name.setText(self.selected.name)
        self.hero_description.setText(("云端音色已准备；选择设备后即可开始。" if self.model_ready(self.selected) else "当前音色尚未在云端准备；请检测服务或选择其他音色。") if self.cloud else ("模型已准备，可以开始变声。" if self.selected.installed else "音色尚未准备，请到音色库下载。"))
        self.hero_art.color, self.hero_art.symbol = self.selected.color, self.selected.symbol
        self.hero_art.set_avatar(self.selected.avatar)
        self.hero_art.update()
        self.hero_badge.setText("可使用")
        self.update_actions()

    def filter_library(self):
        self.stop_preview()
        self.library_page = 0
        self.render_library()

    def filter_library_debounced(self):
        """Coalesce keystrokes so typing never triggers a full rebuild per key.

        Rebuilding the grid costs ~14 ms; running it on every character made
        fast typing feel sluggish. The wire's text still updates immediately,
        only the rebuild is deferred and collapsed into a single pass.
        """
        timer = getattr(self, 'filter_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self.filter_library)
            self.filter_timer = timer
        timer.start(160)
        self.stop_preview()

    def change_collection(self, value):
        self.library_collection = value
        self.filter_library()

    def toggle_favorite(self, model):
        try:
            self.library_preferences.update(model.id, favorite=not self.library_preferences.favorite(model.id))
        except OSError:
            self.show_error('收藏未保存，请检查本机用户数据目录是否可写。')
        self.render_library()

    def edit_model_note(self, model):
        dialog = QInputDialog(self)
        dialog.setWindowTitle('音色私人备注')
        dialog.setLabelText(model.name + '\n仅保存在本机，可用于搜索；最多 160 字。')
        dialog.setTextValue(self.library_preferences.note(model.id))
        from PySide6.QtWidgets import QLineEdit
        dialog.findChild(QLineEdit).setMaxLength(LibraryPreferences.MAX_NOTE)
        dialog.resize(460, 180)
        if dialog.exec() == QInputDialog.Accepted:
            try:
                self.library_preferences.update(model.id, note=dialog.textValue())
            except (OSError, ValueError):
                self.show_error('备注未保存，请检查本机用户数据目录是否可写。')
            self.render_library()

    def change_library_page(self, direction):
        self.stop_preview()
        self.library_page += direction
        self.render_library()

    def render_library(self):
        query = self.search.text().strip().lower()
        filter_value = self.library_filter.currentData()
        preferences = self.library_preferences
        collection = self.library_collection
        matches = [m for m in self.models
                   if query in (m.name + ' ' + m.subtitle + ' ' + ' '.join(m.aliases) + ' ' + preferences.note(m.id)).lower()
                   and (filter_value == 'all' or (filter_value == 'free' and m.free)
                        or (filter_value == 'owned' and self.entitlements.model(m.id)) or filter_value == m.gender)
                   and (collection == 'all' or (collection == 'downloaded' and m.installed)
                        or (collection == 'favorites' and preferences.favorite(m.id)))]
        pages = max(1, math.ceil(len(matches) / 12))
        self.library_page = max(0, min(self.library_page, pages - 1))
        while self.library_grid.count():
            widget = self.library_grid.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        self.model_cards = []
        for i, model in enumerate(matches[self.library_page * 12:(self.library_page + 1) * 12]):
            item, body = card(padding=14)
            body.setSpacing(10)
            art = VoiceArt(model.color, model.symbol, avatar=model.avatar)
            art.setMinimumHeight(150)
            art.setFixedHeight(150)
            body.addWidget(art)
            body.addWidget(label(model.name, "section", True))
            body.addWidget(label(model.subtitle, "muted", True))
            body.addWidget(label("可使用", "badge"), 0, Qt.AlignLeft)
            body.addWidget(label(("云端已准备" if self.model_ready(model) else "云端待准备") if self.cloud else "本地已准备" if model.installed else "免费音色需要下载" if model.free else "模型尚未下载", "muted"))
            personal = FlowLayout()
            favorite = button('★ 已收藏' if preferences.favorite(model.id) else '☆ 收藏',
                              lambda checked=False, m=model: self.toggle_favorite(m), 'favorite')
            favorite.setCheckable(True)
            favorite.setChecked(preferences.favorite(model.id))
            favorite.setAccessibleName(model.name + ' · 收藏')
            personal.addWidget(favorite)
            personal.addWidget(button('编辑备注' if preferences.note(model.id) else '添加备注',
                                      lambda checked=False, m=model: self.edit_model_note(m), 'quiet'))
            body.addLayout(personal)
            if preferences.note(model.id):
                note = label('我的备注：' + preferences.note(model.id), 'muted', True)
                note.setTextFormat(Qt.PlainText)
                body.addWidget(note)
            if model.preview:
                play=button('试听音色',lambda checked=False,m=model:self.preview_voice(m))
                play.setToolTip(model.description)
                body.addWidget(play)
            action = ModelActionButton(self.model_action_text(model), lambda checked=False, m=model: self.select_model(m))
            self.refresh_model_action(model, action)
            body.addWidget(action)
            self.model_cards.append((model, item, action))
        self.library_cards.set_widgets([item for _, item, _ in self.model_cards])
        self.collection_buttons['all'].setText(f'全部音色 · {len(self.models)}')
        self.collection_buttons['downloaded'].setText(f'已下载 · {sum(m.installed for m in self.models)}')
        self.collection_buttons['favorites'].setText(f'收藏夹 · {sum(preferences.favorite(m.id) for m in self.models)}')
        self.library_empty.setText('还没有收藏音色，点击音色卡片上的“☆ 收藏”即可加入。'
                                   if collection == 'favorites' and not any(preferences.favorite(m.id) for m in self.models)
                                   else '暂无已下载音色，可在全部音色中下载。'
                                   if collection == 'downloaded' and not any(m.installed for m in self.models)
                                   else '没有符合条件的音色，请调整筛选或搜索。')
        if matches:
            self.library_empty.setText('')
        self.library_empty.setVisible(not matches)
        self.library_previous.setEnabled(self.library_page > 0)
        self.library_next.setEnabled(self.library_page < pages - 1)
        self.library_page_label.setText(f"{self.library_page + 1} / {pages} 页 · {len(matches)} 个音色")
        if hasattr(self, 'liquid_surface'):
            from .liquid_ui import refresh_favorites
            refresh_favorites(self)

    def sync_model_catalog(self, checked=False):
        if self.cloud or self.catalog_job is not None:
            return
        if self.running or self.loading or self.stopping:
            self.catalog_status.setText('请先停止变声，再同步音色目录。')
            return
        from .account import AccountClient
        from .account_ui import AccountJob
        from .catalog_sync import sync_catalog
        def sync():
            # Public signed metadata requires no login or session renewal.
            client = AccountClient()
            return dict(changed=sync_catalog(client))
        self.catalog_sync_button.setEnabled(False)
        self.catalog_status.setText('正在同步音色目录…')
        self.catalog_job = AccountJob(sync, self)
        def completed(result):
            self.refresh_license()
            self.catalog_status.setText('目录已下载，停止变声后刷新。' if self.running or self.loading or self.stopping
                else f'目录已同步 · {len(self.models)} 个音色；模型按需下载。')
        def failed(message):
            self.catalog_status.setText('目录同步未完成，保留现有目录与离线音色。' + str(message))
        def finished():
            self.catalog_sync_button.setEnabled(True)
            job, self.catalog_job = self.catalog_job, None
            job.deleteLater()
        self.catalog_job.result.connect(completed)
        self.catalog_job.error.connect(failed)
        self.catalog_job.finished.connect(finished)
        self.catalog_job.start()

    def refresh_preview_outputs(self):
        try:
            from .preview_audio import available_outputs, endpoint_identity
            previous = self.preview_output.currentData()
            if not previous:
                path = user_root() / 'preview-output.json'
                if path.is_file() and path.stat().st_size <= 4096:
                    try:
                        stored = json.loads(path.read_text(encoding='utf-8'))
                        identity = stored.get('endpoint_id')
                        if stored.get('schema') == 1 and isinstance(identity, str) and len(identity) <= 512:
                            previous = identity
                    except (OSError, ValueError, AttributeError):
                        pass
            outputs = available_outputs()
            from PySide6.QtMultimedia import QMediaDevices
            default_identity = endpoint_identity(QMediaDevices.defaultAudioOutput().id())
            blocked = self.preview_output.blockSignals(True)
            self.preview_output.clear()
            self.preview_output.addItem('请选择耳机 / 音箱（不会送入 CABLE）', '')
            for device in outputs:
                self.preview_output.addItem(device.description(), endpoint_identity(device.id()))
            # Prefer explicit audition selection, then the selected physical
            # monitor. Never use the system default CABLE output.
            preferred = [previous]
            if not previous:
                monitor = self.selected_audio_device(self.monitor, 'output')
                if self.verified_physical_output(monitor):
                    preferred.append(endpoint_identity(monitor['endpoint_id']))
                preferred.append(default_identity)
                if len(outputs) == 1:
                    preferred.append(endpoint_identity(outputs[0].id()))
            for identity in preferred:
                index = self.preview_output.findData(identity) if identity else -1
                if index > 0:
                    self.preview_output.setCurrentIndex(index)
                    break
            self.preview_output.blockSignals(blocked)
            return bool(outputs)
        except (ImportError, RuntimeError, UnicodeError, OSError) as exc:
            self.model_status.setText('无法加载试听设备：' + str(exc))
            self.add_log('试听设备：' + str(exc))
            return False

    def save_preview_output(self):
        self.stop_preview()
        identity = self.preview_output.currentData()
        if identity:
            try:
                from .domain import atomic_json
                atomic_json(user_root() / 'preview-output.json', dict(schema=1, endpoint_id=identity))
            except OSError as exc:
                self.add_log('试听设备偏好未保存：' + str(exc))

    def preview_failed(self, message):
        if hasattr(self, '_preview_player'):
            try:
                self._preview_player.stop()
            except RuntimeError:
                pass
        self.preview_playing = False
        self.preview_model_id = None
        self.preview_phase = 'failed'
        self.preview_error = str(message)
        self.model_status.setText('试听播放失败：' + message)
        self.add_log('试听：' + message)

    def preview_started(self, output):
        if not self.preview_playing or self.preview_model_id is None:
            return
        self.preview_phase = 'playing'
        self.model_status.setText('正在试听：' + self._preview_model_name + ' → ' + output
                                 + ' · 标准示例，实际效果随输入声音与调音变化')

    def preview_finished(self):
        self.stop_preview()
        self.preview_phase = 'ended'

    def preview_voice(self, model):
        if self.running or self.loading or self.stopping or self.route_checking:
            self.model_status.setText('请先停止变声，再试听音色，避免声音重复处理。')
            return
        if self.preview_playing and self.preview_model_id == model.id:
            self.stop_preview()
            return
        if model.version == 'xvc':
            from .personal_voices import load_reference
            try:
                path = load_reference(model.id)
            except (OSError,ValueError) as exc:
                self.preview_failed(str(exc))
                return
        else:
            path = app_root()/'data/previews'/(model.preview or '')
        if not path.is_file():
            self.model_status.setText('此音色试听暂未准备完成。')
            return
        try:
            from .preview_audio import AudioPreview
            self.stop_preview()
            if self.preview_output.count() <= 1 and not self.refresh_preview_outputs():
                self.preview_failed('未找到可用耳机或音箱，请在“音频与设备”刷新并选择试听输出。')
                return
            if not hasattr(self, '_preview_player'):
                self._preview_player = AudioPreview(self)
                self._preview_player.failed.connect(self.preview_failed)
                self._preview_player.finished.connect(self.preview_finished)
                self._preview_player.started.connect(self.preview_started)
            self._preview_model_name = model.name
            self.preview_playing = True
            self.preview_model_id = model.id
            self.preview_phase = 'preparing'
            self.preview_error = ''
            self.model_status.setText('正在准备试听：' + model.name)
            self._preview_player.play(path, self.preview_output.currentData())
        except (ImportError, RuntimeError, OSError, UnicodeError) as exc:
            self.preview_failed(str(exc))

    def stop_preview(self):
        if hasattr(self,'preview_timer'):self.preview_timer.stop()
        if getattr(self,'preview_playing',False):
            try:self._preview_player.stop()
            except RuntimeError:pass
            self.preview_playing=False
            if hasattr(self,'model_status') and self.model_status.text().startswith(('正在试听', '正在准备试听')):
                self.model_status.setText('试听已结束，可选择音色或继续试听。')
        self.preview_model_id = None
        self.preview_phase = 'idle'
        self.preview_error = ''

    def remote_download_ready(self):
        """开源构建默认不带在线模型仓库：端点缺失时改用本地文件导入。"""
        client = getattr(self.account_panel, 'client', None)
        url = ''
        try:
            url = (client.url if client is not None else '') or ''
        except Exception:
            url = ''
        netloc = urlsplit(url).netloc.lower()
        if not netloc or netloc.endswith('example.com') or netloc in ('localhost', '127.0.0.1'):
            return False
        return True

    def import_model_file(self, model=None):
        """把本机已有的 .pth 注册为该音色的权重，不联网、不做任何校验。"""
        path, _ = QFileDialog.getOpenFileName(
            self, '选择模型文件（.pth）', '', 'RVC 模型 (*.pth)')
        if not path:
            self.model_status.setText('已取消导入。')
            return
        target = model or self.selected
        weight = Path(path)
        try:
            with weight.open('rb') as stream:
                sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        except OSError as error:
            self.show_error('无法读取该文件：' + str(error))
            return
        expected = getattr(target, 'sha256', None)
        locations_path = user_root() / 'model-locations.json'
        try:
            locations = json.loads(locations_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            locations = {}
        if not isinstance(locations, dict):
            locations = {}
        if expected and sha != expected:
            self.model_status.setText('该文件与「%s」不匹配，已按自定义文件登记。' % target.name)
            locations[sha] = str(weight.resolve())
            locations[expected] = str(weight.resolve())
        else:
            locations[expected or sha] = str(weight.resolve())
        try:
            atomic_json(locations_path, locations)
        except OSError as error:
            self.show_error('无法保存模型位置：' + str(error))
            return
        self.models = read_catalog()
        previous, previous_id = self.selected, self.settings.model_id
        self.selected = next((m for m in self.models if m.id == target.id), self.selected)
        self.settings.model_id = self.selected.id
        try:
            self.store.save(self.settings)
        except OSError as error:
            self.selected, self.settings.model_id = previous, previous_id
            self.refresh_selected()
            self.render_library()
            self.model_status.setText('模型已登记，但当前音色选择未保存。')
            self.show_error('音色选择未保存：' + str(error))
            return
        self.model_status.setText('已导入并启用 · ' + target.name)
        self.refresh_selected()
        self.render_library()

    def import_model_folder(self, checked=False):
        directory = QFileDialog.getExistingDirectory(self, '选择包含 .pth 模型文件的文件夹')
        if not directory:
            self.model_status.setText('已取消导入。')
            return
        try:
            from .setup_ui import ModelScan
        except Exception as error:
            self.show_error('无法启动导入：' + str(error))
            return
        self.model_status.setText('正在校验模型文件…')
        self.model_scan = ModelScan(directory, self.models, self)
        self.model_scan.progress.connect(self.model_status.setText)
        self.model_scan.failed.connect(lambda message: self.show_error('导入失败：' + message))
        self.model_scan.result.connect(self.model_folder_imported)
        self.model_scan.start()

    def model_folder_imported(self, result):
        self.models = read_catalog()
        self.selected = next((m for m in self.models if m.id == self.selected.id), self.selected)
        self.model_status.setText(
            '导入完成：新识别 %d 个可用音色（检查 %d 个文件）。' % (result.get('models', 0), result.get('files', 0)))
        self.refresh_selected()
        self.render_library()

    def download_selected(self,model):
        if self.cloud:
            self.model_status.setText("云端模型不会下载到本机，请直接选择已准备的音色。")
            return
        if self.model_download and self.model_download.isRunning():
            self.model_status.setText('已有音色正在下载。可暂停后选择其他音色。');return
        client=self.account_panel.client
        if not self.remote_download_ready():
            if getattr(model, 'installed', False):
                self.model_status.setText('该音色已在本机可用 · ' + model.name)
                return
            self.model_status.setText('该音色未随包提供，可从本机选择 .pth 文件导入。')
            self.import_model_file(model)
            return
        if not client:
            self.model_status.setText('该音色未随包提供，可从本机选择 .pth 文件导入。')
            self.import_model_file(model)
            return
        self.model_download_state = dict(id=model.id, received=0, total=model.size_bytes, phase='connecting')
        try:
            from .setup_ui import ModelDownload
            self.model_download=ModelDownload(model,client,self)
        except Exception as error:
            self.model_download=None
            self.download_failed('无法启动模型下载，请安装最新修复版。'+str(error))
            return
        self.model_download.progress.connect(self.model_status.setText)
        self.model_download.bytes_progress.connect(self.update_model_download_progress)
        self.model_download.failed.connect(self.download_failed)
        self.model_download.result.connect(self.model_downloaded)
        self.model_download.finished.connect(self.download_finished)
        self.download_cancel_button.setEnabled(True)
        self.model_status.setText('正在连接模型服务 · '+model.name)
        self.refresh_download_buttons()
        self.model_download.start()

    def refresh_download_buttons(self):
        for model, _, action in self.model_cards:
            self.refresh_model_action(model, action)

    def update_model_download_progress(self, received, total):
        if not self.model_download_state or total <= 0 or not 0 <= received <= total:
            return
        self.model_download_state.update(received=received, total=total,
                                         phase='verifying' if received == total else 'downloading')
        self.refresh_download_buttons()

    def pause_download(self):
        if self.model_download and self.model_download.isRunning():
            self.model_download.requestInterruption();self.model_status.setText('正在暂停下载，已下载部分会保留…')

    def download_failed(self,message):
        if self.model_download_state:
            paused = self.model_download is not None and self.model_download.isInterruptionRequested()
            self.model_download_state['phase'] = 'paused' if paused else 'failed'
            self.refresh_download_buttons()
        self.model_status.setText(message)
        self.account_panel.refresh();self.refresh_license()
        self.show_error(message)

    def model_downloaded(self,result):
        if self.model_download_state:
            self.model_download_state['phase'] = 'complete'
        self.models=read_catalog()
        if self.selected.id==result['id']:
            self.selected=next(m for m in self.models if m.id==result['id'])
            self.refresh_selected();self.show_page(0)
        self.model_status.setText('下载并校验完成 · '+next(m.name for m in self.models if m.id==result['id']))
        self.render_library()

    def download_finished(self):
        self.download_cancel_button.setEnabled(False)
        if self.model_download:self.model_download.deleteLater();self.model_download=None
        self.refresh_download_buttons()

    def show_audio_setup(self, checked=False, *, reason=""):
        dialog = AudioSetupDialog(self, reason=reason)
        if hasattr(dialog, 'route_ready'):
            dialog.route_ready.connect(self.apply_audio_route)
        dialog.exec()

    def apply_audio_route(self, plan):
        """Apply the planned audio source, playback keys and independent Feed."""
        if self.running or self.loading or self.stopping or self.route_checking:
            self.show_error('请先停止变声，再应用音频方案。')
            return
        if plan.get('kind') != self.settings.route_mode:
            self.show_error('音频配置与当前方案不一致，请重新打开快速设置。')
            return
        if self.settings.route_mode == 'voicemeeter':
            self.voicemeeter_kind = plan.get('voicemeeter_kind', 0)
        self.settings.hostapi = plan.get('hostapi', 'Windows WASAPI')
        self.settings.input_key = plan.get('input_key', self.settings.input_key)
        self.settings.output_key = plan.get('output_key', self.settings.output_key)
        self.settings.monitor_key = plan.get('monitor_key', '')
        self.audio_sink = plan.get('audio_sink')
        if self.requires_independent_feed and self.audio_sink is not None and self.selected_feed_capture() is None:
            from .route_adapters import native_feed_capture_inventory
            self.independent_capture_endpoints = native_feed_capture_inventory()
        self.store.save_audio_sink(self.audio_sink)
        self.syncing = True
        if self.hostapi.findText(self.settings.hostapi) < 0:
            self.hostapi.addItem(self.settings.hostapi)
        self.hostapi.setCurrentText(self.settings.hostapi)
        self.syncing = False
        self.populate_devices()
        self.store.save(self.settings)
        self.update_actions()
        self.action_note.setText('音频通道已同步。选择已准备的音色，点击开始变声；游戏中选择对应虚拟麦克风。')

    def configure_site(self, configuration):
        self.apply_entitlements()
        from .liquid_ui import update_plans
        update_plans(self, configuration)
        service = configuration.get('service_version') or configuration.get('version')
        if isinstance(service, str):
            self.service_version_label.setText('服务版本 '+service)
        self.support_group_label.setText('本地运行 · 离线可用')
        self.support_button.setText('获取帮助')

    def show_usage_privacy(self):
        # 开源版不提供协议弹窗：本软件由使用者自行持有与分发。
        self.show_notice('全部功能直接可用。')

    def open_support(self):
        # Open-source build: no hosted support channel and no account site.
        message = QMessageBox(self)
        message.setWindowTitle('获取帮助')
        message.setTextFormat(Qt.PlainText)
        message.setText('本软件为本地离线版本。')
        message.setInformativeText('设置页可导出诊断信息，导出内容不含原始语音。')
        message.addButton('关闭', QMessageBox.RejectRole)
        message.setAttribute(Qt.WA_DeleteOnClose)
        message.finished.connect(lambda _: setattr(self, 'support_info_dialog', None))
        self.support_info_dialog = message
        message.show()


    def offer_support(self, message):
        # Open-source build: no fundraising / support prompts.
        return
        if time.monotonic() < self.support_prompt_after or message in self.support_prompt_messages:
            return
        if self.support_dialog is not None and self.support_dialog.isVisible():
            return
        self.support_prompt_after = time.monotonic()+90
        self.support_prompt_messages.add(message)
        dialog = QMessageBox(self)
        dialog.setWindowTitle('遇到配置或运行问题？')
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(message[:800])
        dialog.setInformativeText('请通过项目仓库的 Issue 反馈。')
        join = dialog.addButton('导出诊断信息', QMessageBox.ActionRole)
        join.clicked.connect(self.open_support)
        dialog.addButton('先自行检查', QMessageBox.RejectRole)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.finished.connect(lambda _: setattr(self, 'support_dialog', None))
        self.support_dialog = dialog
        dialog.show()

    def apply_entitlements(self):
        # Open-source build: one state only, everything unlocked.
        self.account_tier.setText("全部可用")
        advanced = self.entitlements.feature("advanced_tuning")
        self.formant.setEnabled(advanced)
        self.rms_mix.setEnabled(advanced)
        self.formant.setToolTip("")
        self.update_denoise_controls()
        self.license_status.setText(self.entitlements.message)
        for model, frame, action in self.model_cards:
            self.refresh_model_action(model, action)

    def normalize_free_denoise(self):
        """Old saved or restored settings cannot leak paid strength into a free session."""
        if self.entitlements.feature('advanced_tuning'):
            return
        self.settings.denoise_strength = .75
        previous = self.denoise_strength.slider.blockSignals(True)
        self.denoise_strength.set_value(75)
        self.denoise_strength.slider.blockSignals(previous)

    def update_denoise_controls(self):
        self.normalize_free_denoise()
        advanced = self.entitlements.feature('advanced_tuning')
        self.denoise_strength.setEnabled(advanced and not self.loading and not self.stopping)
        hint = '推荐 75% · 更高强度抑制更多环境声；背景人声不一定能完全过滤。'
        if not self.input_noise.isChecked():
            hint += ' 开启“麦克风降噪”后生效。'
        self.denoise_hint.setText(hint)
        self.denoise_strength.setToolTip(hint)

    def refresh_license(self):
        models=read_catalog()
        if models!=self.models and not (self.running or self.loading or self.stopping):
            self.models=models
            self.selected=next((m for m in models if m.id==self.selected.id),models[0])
            self.settings.model_id=self.selected.id
            self.render_library()
            self.refresh_selected()
        current = load_entitlements(user_root() / "license.json", app_root() / "data/license-public-key.txt")
        if not current.model(self.selected.id) and (self.running or self.loading):
            self.stop()
            self.show_error('当前音色不可用，已停止变声。请切换其他音色后重试。')
        if current != self.entitlements:
            self.entitlements = current
            if self.recording and not current.feature('recording'):
                self.bridge.send({'command':'record','path':''})
            if not current.feature("advanced_tuning"):
                self.formant.set_value(0)
                self.settings.index_rate = 0
                self.settings.rms_mix_rate = 1
                self.rms_mix.set_value(1)
                self.normalize_free_denoise()
                self.schedule_parameters()
            self.apply_entitlements()
            self.refresh_selected()
        elif self.cloud:
            self.update_actions()

    def plan_details(self, tier):
        self.show_notice('音色库中的全部音色与全部功能都已开放。')

    def import_license(self):
        self.show_notice('全部音色与功能已经就绪，无需任何额外步骤。')
    def probe(self):
        if getattr(getattr(self, 'speaker_focus', None), 'busy', False):
            return
        if self.running or self.loading or self.probing or self.route_checking or self.stopping:
            return
        if self.runtime_resources_required():
            self.prepare_runtime_resources()
            return
        try:
            self.last_run_error = ''
            component = self.registry.select(self.settings.component, [v["name"] for v in self.accelerators])
            self.probing = True
            self.startup_started = time.monotonic()
            self.startup_message = "正在启动设备检测组件…"
            self.status_badge.setText("正在检测设备…")
            self.add_log(f"正在检测：{component.name}")
            self.bridge.request(component, {"command": "probe"})
            self.update_actions()
            self.update_startup_status()
        except Exception as exc:
            self.last_run_error = str(exc)
            self.show_error(str(exc))

    def on_worker(self, data):
        event = data.get("event")
        self.library_ear_return.handle(data)
        if event == 'monitor':
            self.update_actions()
            return
        if event == 'health':
            self.last_audio_health = {key: data[key] for key in (
                'stage_timings_ms', 'rvc_stage_host_ms', 'stream_recovery', 'output_levels', 'model_context',
                'processing_timings', 'input_queue_wait_ms', 'input_block_age_ms', 'block_ms',
                'underruns', 'dropped', 'audio_status', 'pipeline_latency', 'monitor_underruns', 'infer_ms',
                'f0_calibration', 'f0_analysis', 'speaker_focus') if key in data}
        elif event == 'error' and isinstance(data.get('stream_recovery'), dict):
            self.last_audio_health = {**getattr(self, 'last_audio_health', {}),
                                      'stream_recovery': data['stream_recovery']}
        elif event == 'state' and data.get('state') == 'loading':
            self.last_audio_health = {}
        if event == 'noise_calibration':
            if self.noise_rack_panel is not None:
                self.noise_rack_panel.calibration(data)
        elif event == 'noise_profile_invalidated':
            if self.noise_rack_panel is not None:
                self.noise_rack_panel.invalidate(data['message'])
        elif event == "probe":
            capabilities = data.get('audio_sink_capabilities', [])
            self.audio_sink_capabilities = {value for value in capabilities if isinstance(value, str)} if isinstance(capabilities, list) else set()
            captures = data.get('independent_capture_endpoints')
            if 'independent_capture_endpoints' in data:
                self.independent_capture_endpoints = (captures if isinstance(captures, list)
                    and all(isinstance(row, dict) for row in captures) else [])
            else:
                self.independent_capture_endpoints = None
            self.probing = False
            self.probe_result = data
            self.devices, self.accelerators = data["devices"], data["accelerators"]
            if not self.cloud:
                from .audio_inventory import summarize_audio_devices
                from .domain import atomic_json
                summary = summarize_audio_devices(self.devices)
                try:
                    atomic_json(user_root() / 'diagnostics/audio-probe.json', summary)
                except OSError:
                    self.add_log('设备检测已完成，设备诊断文件暂时无法保存。')
                self.add_log(f'检测到 {summary["device_count"]} 个音频设备；已确认 {summary["physical_input_count"]} 个 WASAPI 实体麦克风。')
            if not self.cloud and self.settings.route_mode == 'voicemeeter':
                from .routing import read_voicemeeter_kind
                self.voicemeeter_kind = read_voicemeeter_kind()
            if not self.cloud:
                self.suggest_audio_devices()
            available_apis = {d["hostapi_name"] for d in self.devices}
            apis = [name for name in ("Windows WASAPI", "MME", "Windows DirectSound", "ASIO", "Windows WDM-KS") if name in available_apis]
            apis.extend(sorted(available_apis - set(apis)))
            self.syncing = True
            self.hostapi.clear()
            self.hostapi.addItems(apis)
            for i, api in enumerate(apis):
                self.hostapi.setItemData(i, '推荐：支持实体硬件身份验证和声域内置虚拟声卡。' if api == 'Windows WASAPI'
                                        else 'Windows 兼容音频引擎；内置声卡一键配置请使用 Windows WASAPI。', Qt.ToolTipRole)
            self.hostapi.setCurrentText(self.probe_audio_api(apis))
            self.syncing = False
            self.populate_devices()
            self.populate_accelerators()
            self.status_badge.setText("设备检测完成")
            if self.cloud:
                available = data.get("available_model_ids", [])
                self.available_model_ids = frozenset(value for value in available if isinstance(value, str)) if isinstance(available, list) else frozenset()
                self.add_log(f"设备检测完成 · 加密云端 · {len(self.available_model_ids)} 个音色已准备")
                self.footer_label.setText("加密云端变声 · 语音按需处理，默认不保存")
                for status in self.runtime_labels.values():
                    status.setText("云端已连接" if self.available_model_ids else "云端暂未就绪")
                self.render_library()
                self.refresh_selected()
            else:
                self.add_log(f"设备检测完成 · Torch {data['torch']} · {len(self.accelerators)} 个加速设备")
                self.footer_label.setText("设备已检测 · 尚未变声")
                self.update_actions()
        elif event == "state":
            if data["state"] == 'stopping':
                self.running = self.loading = False
                self.stopping = True
                self.status_badge.setText('正在停止…')
                self.update_actions()
                return
            if self.stopping and data["state"] != "idle":
                return
            self.loading = data["state"] == "loading"
            self.running = data["state"] == "running"
            if data["state"] == "idle":
                self.stopping = False
            self.status_badge.setText({"loading": "正在加载音色…", "running": "●  变声中", "idle": "已停止"}.get(data["state"], "正在处理"))
            if self.running:
                if not self.cloud:
                    self.last_inference_execution = data.get('inference_execution')
                    self.active_device_name = data.get('device', '设备未知')
                    self.footer_label.setText(execution_caption(self.last_inference_execution, self.active_device_name))
                    self.execution_status.setText(execution_detail(self.last_inference_execution))
                pair = self.selected_standard_route() if not self.cloud else None
                if self.audio_sink is not None:
                    output_status = '独立 Feed 已启动，等待游戏 / OBS 打开虚拟麦；提交不代表已送达。'
                elif pair:
                    output_status = f'变声线路：{pair[0]["name"]} → {pair[1]["name"]}。\nOBS 麦克风请选择上述录音端，实际收音需在 OBS 中确认。'
                else:
                    output_status = '处理后的声音输出到所选设备，可随时停止。'
                self.action_note.setText(f"{data['device']} · 音频块 {data['block_ms']:g} ms\n{output_status}")
                self.add_log("变声已启动 · " + data["device"])
            elif not self.loading:
                if not self.cloud:
                    self.footer_label.setText('已停止 · 当前没有变声推理')
                    self.execution_status.setText('推理已停止；实际后端会在下次开始变声时重新核对。')
                self.wave.set_level(0, False)
                self.output_meter.setValue(0)
                self.recording = False
                self.record_button.setText("录制变声 · 年度 / 永久")
            self.update_actions()
            self.update_output_hint()
            if data["state"] == "idle" and self.switch_target:
                target, self.switch_target = self.switch_target, None
                self.select_model(target)
            if data["state"] == "idle" and getattr(self, 'speaker_focus', None):
                self.speaker_focus.on_idle(data)
        elif event == "progress":
            if self.stopping:
                return
            self.startup_message = data["message"]
            self.update_startup_status()
            self.add_log(data["message"])
        elif event == "health":
            if not self.cloud and isinstance(data.get('inference_execution'), dict):
                self.last_inference_execution = data['inference_execution']
                self.execution_status.setText(execution_detail(self.last_inference_execution))
                if self.running:
                    self.footer_label.setText(execution_caption(self.last_inference_execution,
                        getattr(self, 'active_device_name', '设备未知')))
            if self.noise_rack_panel is not None:
                self.noise_rack_panel.update_runtime(data.get('input_rack'))
            timings = data.get("processing_timings", {})
            p95 = timings.get("p95_ms")
            self.infer_label.setText(f"处理耗时 {data['infer_ms']:g} ms" + (f" · P95 {p95:.0f} ms" if p95 is not None else ""))
            # Detailed timings remain diagnostics; driver buffers are not the
            # microphone-to-headphone delay and must not be labelled as such.
            streams = data.get("audio_streams", {})
            latency = streams.get("stream_latencies_ms", {})
            self.infer_label.setToolTip("最近处理耗时的 95% 不超过 P95。\n" +
                "设备缓冲：" + "、".join(f"{name} {value:.1f} ms" for name, value in latency.items() if value is not None) +
                "\n设备缓冲和音频块均不等于完整变声延迟。")
            stages = data.get('stage_timings_ms', {})
            if all(isinstance(stages.get(key), (int, float)) and math.isfinite(stages[key])
                   for key in ('model_submit', 'readback_wait')):
                self.infer_label.setToolTip(self.infer_label.toolTip() +
                    f"\n模型主机阶段 {stages['model_submit']:.1f} ms · 等待／回读 {stages['readback_wait']:.1f} ms。"
                    '\n主机阶段包含调度或隐式等待，回读包含设备完成等待，均不是独立 GPU 算子耗时。')
            from .audio_latency import latency_diagnostic_text
            scheduling = latency_diagnostic_text(data.get('pipeline_latency'))
            if scheduling:
                self.infer_label.setToolTip(self.infer_label.toolTip()+'\n'+scheduling)
            f0 = data.get('f0_analysis')
            if isinstance(f0, dict):
                history = f0.get('analysis_ms')
                if type(history) in (int, float) and math.isfinite(history):
                    self.infer_label.setToolTip(self.infer_label.toolTip()+
                        f"\nF0 分析历史 {history:g} ms（不等于新增前视）。")
            input_status = '降噪已开启' if data.get('input_denoise', self.settings.input_denoise) else '降噪关闭'
            if (data.get('speaker_focus') or {}).get('enabled'):
                input_status = '只听我说已开启'
            self.health_label.setText(f"实际音频块 {data.get('block_ms', self.settings.block_time * 1000):g} ms  ·  "
                f"{input_status}  ·  输出欠载 {data['underruns']}")
            levels = data.get('output_levels')
            if isinstance(levels, dict):
                def peak_text(value):
                    return f'{20*math.log10(value):.1f} dBFS' if isinstance(value, (int, float)) and math.isfinite(value) and value > 1e-8 else '静音'
                reduction = levels.get('limiter_reduction_db', 0)
                reduction = reduction if isinstance(reduction, (int, float)) and math.isfinite(reduction) else 0
                text = (f"麦克风峰值 {peak_text(levels.get('input_peak'))} · "
                        f"输出峰值 {peak_text(levels.get('output_peak'))} · 过载保护 {reduction:g} dB")
                if levels.get('input_near_full_scale_samples', 0):
                    text += '\n麦克风接近满幅，建议降低麦克风设备的增益。'
                elif reduction > 6:
                    text += '\n输出压限较多，可适当降低输出音量。'
                self.level_label.setText(text)
            sink_status = data.get('audio_sink') or streams.get('audio_sink')
            if self.audio_sink is not None and isinstance(sink_status, dict):
                queued = sink_status.get('queued_ms')
                detail = f' · Feed排队 {queued:g} ms' if isinstance(queued, (int, float)) and not isinstance(queued, bool) and math.isfinite(queued) else ''
                self.health_label.setText(self.health_label.text() + detail + ' · 虚拟麦送达未验证')
                tooltip = '此电平是处理后待提交的音频，不代表游戏已从虚拟麦收到声音。'
                silence = sink_status.get('driver_silence_frames')
                overflow = sink_status.get('driver_rejected_overflow_frames')
                if (sink_status.get('kind') == NATIVE_AUDIO_SINK
                        and type(silence) is int and silence >= 0 and type(overflow) is int and overflow >= 0):
                    tooltip += f'\n本次变声驱动补零 {silence} 帧（含启动等待），队列满拒收 {overflow} 帧。'
                self.output_meter.setToolTip(tooltip)
            elif not self.cloud and self.settings.route_mode in ('voicemeeter', 'cable'):
                self.output_meter.setToolTip('此电平是声域处理后的输出；OBS 是否选中正确录音端，需要在 OBS 中确认。')
            self.wave.set_level(data["input_level"], True)
            self.output_meter.setValue(min(100, round(data["output_level"] * 100)))
            if data.get("recording_error"):
                self.add_log("录音写入失败：" + data["recording_error"])
            monitor_status = data.get('monitor_audio_status')
            if isinstance(monitor_status, dict) and monitor_status.get('state') in {'disabled', 'failed', 'disconnected'}:
                self.health_label.setText(self.health_label.text() + ' · 耳机监听已关闭，虚拟麦继续运行')
        elif event == "performance":
            if self.stopping:
                return
            self.action_note.setText(data['message'])
            self.add_log(data['message'])
        elif event == "warning":
            # Optional monitoring can fail independently of the game/OBS feed.
            # A warning must never open the fatal support dialog or clear the
            # running state of a still healthy virtual microphone.
            message = data.get('message')
            if isinstance(message, str) and message:
                self.action_note.setText(message)
                self.add_log(message)
        elif event == "error":
            self.last_run_error = data['message']
            self.show_error(data["message"])
        elif event == "recording":
            self.recording = data["active"]
            self.record_button.setText("停止录音" if self.recording else "录制变声 · 年度 / 永久")
            self.add_log("开始录音" if self.recording else "录音已结束")

    def set_busy(self, busy):
        if not busy:
            self.probing = False
        self.update_actions()

    def suggest_audio_devices(self):
        """Suggest proven hardware only when the user has no saved selection."""
        from .routing import WindowsAudio, endpoint_kind, make_plan
        for attribute, direction in [('input_key', 'input'), ('output_key', 'output'), ('monitor_key', 'output')]:
            setattr(self.settings, attribute, self.migrate_audio_key(getattr(self.settings, attribute), direction))
        # An unavailable saved endpoint remains selected until the user explicitly
        # chooses another one. A probe must never substitute a different mic.
        selected_in = [d for d in self.devices if d.get('key') == self.settings.input_key and d.get('max_input_channels', 0) > 0]
        if self.settings.input_key and len(selected_in) != 1:
            return
        if self.settings.input_key and (self.audio_sink is not None or
                                        self.settings.output_key and not self.requires_independent_feed):
            return
        try:
            audio = WindowsAudio()
            plan = make_plan(self.devices,audio.endpoints(),audio.defaults(),self.settings.input_key,
                             route_mode=self.settings.route_mode)
            if self.settings.route_mode == 'voicemeeter':
                self.voicemeeter_kind = plan.voicemeeter_kind
            if not self.settings.input_key:
                self.settings.hostapi = plan.hostapi
                self.settings.input_key = plan.input_key
            if self.requires_independent_feed and self.independent_capture_endpoints is not None:
                self.settings.output_key = ''
            elif self.requires_independent_feed or not self.settings.output_key:
                self.settings.output_key = plan.output_key
                self.audio_sink = plan.audio_sink
            self.add_log('已推荐已核验音频通道：'+plan.input_name+' → '+plan.output_name)
        except (OSError,ValueError,RuntimeError):
            if self.settings.route_mode in ('voicemeeter', 'cable') and not self.cloud:
                return
            # Local listening is a useful fallback only when the actual physical
            # endpoints can be selected uniquely, without using display labels.
            physical = [d for d in self.devices if endpoint_kind(d) == 'physical'
                        and d.get('identity_status') == 'resolved' and d.get('endpoint_id')
                        and d.get('endpoint_state') == 1]
            if not self.settings.input_key:
                inputs = [d for d in physical if d.get('endpoint_flow') == 1
                          and d.get('max_input_channels', 0) > 0 and not d.get('max_output_channels', 0)]
                if len(inputs) == 1:
                    self.settings.hostapi = inputs[0]['hostapi_name']
                    self.settings.input_key = inputs[0]['key']
            inputs = [d for d in physical if d.get('key') == self.settings.input_key]
            if not self.requires_independent_feed and not self.settings.output_key and len(inputs) == 1:
                outputs = [d for d in physical if d.get('hostapi_name') == self.settings.hostapi
                           and d.get('endpoint_flow') == 0 and d.get('max_output_channels', 0) > 0
                           and not d.get('max_input_channels', 0)]
                group = inputs[0].get('hardware_group')
                paired = [d for d in outputs if group and d.get('hardware_group') == group]
                preferred = paired[0] if len(paired) == 1 else outputs[0] if len(outputs) == 1 else None
                if preferred:
                    self.settings.output_key = preferred['key']

    def migrate_audio_key(self, key, direction):
        """Migrate one exact legacy tuple; never recover a device by its name."""
        from .runtime import legacy_device_key
        if not key:
            return key
        try:
            value = json.loads(key)
            if (not isinstance(value, list) or len(value) != 4
                    or not isinstance(value[0], str) or not isinstance(value[1], str)
                    or any(type(channels) is not int or channels < 0 for channels in value[2:])):
                return key
        except (ValueError, TypeError):
            return key
        canonical = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        matches = [d for d in self.devices if d.get(f'max_{direction}_channels', 0) > 0
                   and legacy_device_key(d) == canonical]
        return matches[0]['key'] if len(matches) == 1 else key

    def selected_audio_device(self, combo, direction):
        key = combo.currentData()
        if not key:
            return None
        matches = [d for d in self.devices if d.get('key') == key
                   and d.get('hostapi_name') == self.hostapi.currentText()
                   and d.get(f'max_{direction}_channels', 0) > 0
                   and (d.get('identity_status') != 'resolved' or d.get('endpoint_state') == 1)]
        selected = matches[0] if len(matches) == 1 else None
        # This driver's render endpoint is not a verified standard cable.
        # Even a saved key must use the explicit Feed route, never this output.
        if combo is self.output and selected:
            from .routing import endpoint_kind
            if self.settings.route_mode == 'voicemeeter' and not self.cloud:
                return selected if any(row[0].get('key') == key for row in self.voicemeeter_routes()) else None
            if self.settings.route_mode == 'cable' and not self.cloud:
                return selected if any(row[0].get('key') == key for row in self.cable_routes()) else None
            if endpoint_kind(selected) == 'virtual':
                return None
        if self.settings.route_mode in ('voicemeeter', 'cable') and not self.cloud and selected:
            if combo is self.mic and not self.selectable_input(selected):
                return None
            if combo is self.monitor and not self.verified_physical_output(selected):
                return None
        return selected

    def change_route_mode(self):
        if self.syncing:
            return
        mode = self.route_mode.currentData()
        if mode == self.settings.route_mode:
            return
        if (self.cloud or self.running or self.loading or self.stopping or self.probing
                or self.route_checking or getattr(self, 'resource_dialog', None) is not None):
            self.route_mode.blockSignals(True)
            self.route_mode.setCurrentIndex(max(0, self.route_mode.findData(self.settings.route_mode)))
            self.route_mode.blockSignals(False)
            self.action_note.setText('请先停止变声并等待当前操作结束，再切换音频方案。')
            return
        try:
            self.stop_preview()
            self.parameter_timer.stop()
            current = self.collect_settings()
            saved = self.store.set_route_mode(mode, current_settings=current)
        except Exception as exc:
            self.route_mode.blockSignals(True)
            self.route_mode.setCurrentIndex(max(0, self.route_mode.findData(self.settings.route_mode)))
            self.route_mode.blockSignals(False)
            self.show_error('音频方案未切换，请检查保存位置后重试：' + str(exc))
            return
        self.settings = saved
        self.audio_sink = None
        if mode == 'voicemeeter':
            from .routing import read_voicemeeter_kind
            self.voicemeeter_kind = read_voicemeeter_kind()
        else:
            self.voicemeeter_kind = 0
        self.populate_devices(persist=False)
        self.action_note.setText('已切换音频方案并清除旧输出。请重新选择输出或打开一键音频配置。')
        if mode == 'dubbing_compat':
            QTimer.singleShot(0, self.refresh_endpoint_aliases)

    def refresh_endpoint_aliases(self):
        if self.cloud or self.settings.route_mode != 'dubbing_compat' or self.endpoint_alias_task is not None:
            return
        task = EndpointAliasTask(self)
        self.endpoint_alias_task = task
        self.endpoint_alias_note.setText('正在后台核验兼容声卡并更新音频端点显示名。')
        self.endpoint_alias_note.show()
        self.endpoint_alias_retry.setEnabled(False)
        task.result.connect(self.endpoint_alias_finished)
        def finished():
            self.endpoint_alias_task = None
            task.deleteLater()
            self.endpoint_alias_retry.setEnabled(True)
        task.finished.connect(finished)
        task.start()

    def endpoint_alias_finished(self, result):
        message = result.get('message', '显示名尚未完成，请重试。')
        failures = result.get('failures') or []
        if failures:
            message += '\n' + str(failures[0].get('message', ''))
        self.endpoint_alias_note.setText(message)
        self.endpoint_alias_note.setVisible(self.settings.route_mode == 'dubbing_compat')
        self.endpoint_alias_retry.setVisible(self.settings.route_mode == 'dubbing_compat' and result.get('status') != 'ready')
        self.add_log('兼容声卡显示名：' + message)
        if result.get('renamed'):
            self.endpoint_alias_note.setText(message + '\n请刷新音频设备列表；已打开的游戏可能需要重新打开。')

    def voicemeeter_routes(self):
        from .routing import voicemeeter_pairs
        from .audio_inventory import routing_endpoints
        rows = [d for d in self.devices if d.get('hostapi_name') == self.hostapi.currentText()]
        endpoints = routing_endpoints(rows)
        return voicemeeter_pairs(rows, endpoints, self.voicemeeter_kind or 1)

    def cable_routes(self):
        from .routing import cable_pairs
        from .audio_inventory import routing_endpoints
        rows = [d for d in self.devices if d.get('hostapi_name') == self.hostapi.currentText()]
        endpoints = routing_endpoints(rows)
        return cable_pairs(rows, endpoints)

    def selected_standard_route(self):
        pairs = self.voicemeeter_routes() if self.settings.route_mode == 'voicemeeter' else [
            (out, cap, 0) for out, cap in self.cable_routes()] if self.settings.route_mode == 'cable' else []
        key = self.output.currentData()
        matches = [pair for pair in pairs if pair[0].get('key') == key]
        return matches[0] if len(matches) == 1 else None

    def show_advanced_audio_settings(self, checked=False):
        visible = checked or bool(self.hostapi.currentText() and self.hostapi.currentText() != 'Windows WASAPI')
        self.hostapi_label.setVisible(visible)
        self.hostapi.setVisible(visible)
        self.route_diagnostic.setVisible(checked and bool(self.route_diagnostic.text()))

    @property
    def requires_independent_feed(self):
        return self.attestation_test and self.settings.route_mode == 'independent'

    def copy_obs_input_name(self):
        pair = self.selected_standard_route()
        if pair is None:
            return
        QApplication.clipboard().setText(pair[1]['name'])
        self.action_note.setText('已复制 OBS 应选的麦克风：' + pair[1]['name'])

    def probe_audio_api(self, available):
        """Repair a mismatched API using a unique saved endpoint, never its label."""
        if (not self.cloud and 'Windows WASAPI' in available
                and (self.requires_independent_feed or self.audio_sink is not None
                     or self.settings.route_mode in ('cable', 'voicemeeter'))):
            return 'Windows WASAPI'
        matches = [d for d in self.devices if d.get('key') == self.settings.input_key
                   and d.get('identity_status') == 'resolved' and d.get('endpoint_id')
                   and d.get('endpoint_state') == 1 and d.get('max_input_channels', 0) > 0]
        if len(matches) == 1 and matches[0].get('hostapi_name') in available:
            return matches[0]['hostapi_name']
        if self.settings.hostapi in available:
            return self.settings.hostapi
        return 'Windows WASAPI' if 'Windows WASAPI' in available else available[0] if available else ''

    def use_recommended_audio_mode(self):
        if self.running or self.loading or self.stopping or self.probing or self.route_checking:
            return
        if self.hostapi.findText('Windows WASAPI') < 0:
            return
        self.hostapi.setCurrentText('Windows WASAPI')
        # Opaque endpoint keys are retained. Unknown MME devices cannot be
        # matched to WASAPI by a friendly name or a PortAudio index.
        self.action_note.setText('已切换到推荐音频模式。请选择实体麦克风，再点“一键配置电脑音频”；原设备身份仍保留。')

    @staticmethod
    def verified_physical_input(device):
        from .routing import endpoint_kind
        return bool(device and endpoint_kind(device) == 'physical'
                    and device.get('identity_status') == 'resolved' and device.get('endpoint_id')
                    and type(device.get('endpoint_flow')) is int and device.get('endpoint_flow') == 1
                    and type(device.get('endpoint_state')) is int and device.get('endpoint_state') == 1
                    and device.get('max_input_channels', 0) > 0 and not device.get('max_output_channels', 0))

    def selectable_input(self, device):
        from .audio_inventory import manual_capture_kind
        return self.verified_physical_input(device) or manual_capture_kind(device) is not None

    @staticmethod
    def verified_physical_output(device):
        from .routing import endpoint_kind
        return bool(device and endpoint_kind(device) == 'physical'
                    and device.get('identity_status') == 'resolved' and device.get('endpoint_id')
                    and type(device.get('endpoint_flow')) is int and device.get('endpoint_flow') == 0
                    and type(device.get('endpoint_state')) is int and device.get('endpoint_state') == 1
                    and device.get('max_output_channels', 0) > 0 and not device.get('max_input_channels', 0))

    @staticmethod
    def audio_identity_description(device):
        """Keep endpoint identity distinct from a proven physical/virtual role."""
        from .routing import endpoint_kind
        from .audio_inventory import manual_capture_kind
        manual = manual_capture_kind(device)
        if manual == 'line':
            return 'USB 线路输入 · 手动', '请确认声卡通道连接麦克风，避免选择混音回送。'
        if manual == 'rack':
            return '软件录音端 · 手动', '仅在确认是机架的录音输出后选择，避免回送。'
        kind = endpoint_kind(device)
        if kind == 'physical':
            if 'line_or_analog_capture_ks_subtype' in device.get('classification_evidence', ()):
                return '线路输入', '已确认外置声卡或音频接口的实体线路输入，可用作麦克风原声。'
            return '实体设备', '已根据 Windows 端点和硬件关联确认实体设备。'
        if kind == 'virtual':
            return '虚拟设备', '已根据驱动及硬件标识确认虚拟音频设备。'
        if device.get('identity_status') == 'resolved' and device.get('endpoint_id'):
            return '硬件类型待确认', '已识别 Windows 音频端点，但尚未确认实体或虚拟硬件类型；这不是账号或驱动签名验证失败。'
        return '端点身份待确认', '当前音频引擎未提供稳定的 Windows 硬件端点身份；这不表示麦克风不存在。可手动本机试听，自动配置请使用 Windows WASAPI 下已确认的实体麦克风。'

    def input_identity_message(self):
        selected = self.selected_audio_device(self.mic, 'input')
        if not selected:
            api = self.hostapi.currentText()
            if (not self.cloud and self.probe_result
                    and (api == 'Windows WASAPI' or self.settings.route_mode in ('cable', 'voicemeeter'))):
                inputs = [row for row in self.devices if row.get('hostapi_name') == api
                          and row.get('max_input_channels', 0) > 0
                          and row.get('endpoint_loopback') is not True and row.get('endpoint_flow') != 0
                          and (row.get('identity_status') != 'resolved' or row.get('endpoint_state') == 1)]
                windows_help = '请在 Windows「声音 → 输入」检查声卡的麦克风或线路输入，启用后点“刷新”。如果只有机架的 ASIO 列表可见，请核对声卡的 Windows 录音驱动。'
                if not inputs:
                    return '尚未读取到录音设备。' + windows_help
                if not any(self.selectable_input(row) for row in inputs):
                    if any(row.get('identity_status') != 'resolved' or row.get('classification') == 'unknown' for row in inputs):
                        return f'已读取到 {len(inputs)} 个录音设备，但实体硬件信息尚未确认。请切换到 Windows WASAPI 或刷新，可导出音频诊断。'
                    return '已读取到虚拟录音设备，尚未读取到实体麦克风或线路输入。' + windows_help
            return ''
        if self.verified_physical_input(selected):
            return ''
        if self.selectable_input(selected):
            return self.audio_identity_description(selected)[1]
        from .routing import endpoint_kind
        if endpoint_kind(selected) == 'virtual':
            message = '当前选择的是虚拟输入。声域内置声卡线路需要实体麦克风原声输入；游戏 / OBS 再选择“声域虚拟麦”。'
        else:
            _, message = self.audio_identity_description(selected)
            message += '\n可选择“本机耳机试听”手动试用此输入；游戏 / OBS 线路和一键配置请选已确认的实体麦克风。'
        physical = [d for d in self.devices if d.get('hostapi_name') == 'Windows WASAPI'
                    and self.verified_physical_input(d)]
        if physical:
            message += '\n可选实体输入：' + '、'.join(d.get('name', '实体麦克风') for d in physical[:3])
            if len(physical) > 3:
                message += '等'
            message += '。请按实际使用设备选择。'
        return message

    def populate_devices(self, *, persist=True):
        if self.syncing:
            return
        from .routing import endpoint_kind
        api = self.hostapi.currentText()
        vm_mode = self.settings.route_mode == 'voicemeeter' and not self.cloud
        cable_mode = self.settings.route_mode == 'cable' and not self.cloud
        standard_route = vm_mode or cable_mode
        self.syncing = True
        self.route_mode.setCurrentIndex(max(0, self.route_mode.findData(self.settings.route_mode)))
        self.output_route.setVisible(not standard_route)
        self.output_route_label.setVisible(not standard_route)
        self.output.setVisible(not self.requires_independent_feed)
        self.output_label.setVisible(not self.requires_independent_feed)
        self.output_route_label.setText('② 声域虚拟麦 · 兼容模式 · 游戏 / OBS 收音' if self.settings.route_mode == 'dubbing_compat' else '② 声域内置虚拟声卡 · 游戏 / OBS 收音')
        self.endpoint_alias_note.setVisible(self.settings.route_mode == 'dubbing_compat' and bool(self.endpoint_alias_note.text()))
        self.endpoint_alias_retry.setVisible(self.settings.route_mode == 'dubbing_compat' and bool(self.endpoint_alias_note.text()))
        self.output_label.setText('② 变声线路 · 发送端 → OBS 麦克风' if standard_route else '本机试听耳机')
        self.hostapi.setToolTip('VB-CABLE 使用 Windows WASAPI，OBS 选择对应的录音端。' if cable_mode else '这是 Windows 音频引擎。Voicemeeter 方案使用已核验的播放输入与对应 B 总线录音端。' if vm_mode else
                               '这是 Windows 音频引擎，不是声卡名称。声域内置虚拟声卡使用 Windows WASAPI；游戏 / OBS 的麦克风请选择“声域虚拟麦”。')
        self.mic.setToolTip('选择实体麦克风作为原声输入；OBS 选择下方显示的 VB-CABLE 录音设备。' if cable_mode else '选择 USB、耳机或其他实体麦克风作为原声输入；游戏 / OBS 选择下方显示的 Voicemeeter 录音设备。' if vm_mode else
                            '选择 USB、耳机或其他实体麦克风作为原声输入；“声域虚拟麦”是游戏接收变声的设备。')
        self.populate_feed_routes()
        for combo, direction, previous in [(self.mic, "input", self.settings.input_key), (self.output, "output", self.settings.output_key), (self.monitor, "output", self.settings.monitor_key)]:
            combo.clear()
            if combo is self.monitor:
                combo.addItem("关闭监听", "")
            previous = self.migrate_audio_key(previous, direction)
            candidates = [d for d in self.devices if d["hostapi_name"] == api and d[f"max_{direction}_channels"] > 0]
            if standard_route:
                if combo is self.output:
                    candidates = [row[0] for row in (self.cable_routes() if cable_mode else self.voicemeeter_routes())]
                elif combo is self.mic:
                    candidates = [d for d in candidates if self.selectable_input(d)]
                else:
                    candidates = [d for d in candidates if self.verified_physical_output(d)]
            elif combo is self.output or combo is self.monitor:
                candidates = [d for d in candidates if endpoint_kind(d) != 'virtual']
            if combo is self.output:
                candidates.sort(key=lambda d: 0 if endpoint_kind(d) == 'physical' else 1)
            elif combo is self.mic:
                candidates.sort(key=lambda d: {'physical': 0, 'unknown': 1, 'virtual': 2}[endpoint_kind(d)])
            for d in candidates:
                description, explanation = self.audio_identity_description(d)
                if standard_route and combo is self.output:
                    pairs = self.voicemeeter_routes() if vm_mode else [(out, cap, 0) for out, cap in self.cable_routes()]
                    pair = next(row for row in pairs if row[0]['key'] == d['key'])
                    prefix = f'B{pair[2]} · ' if pair[2] else ''
                    if cable_mode and d.get('endpoint_form_factor', d.get('form_factor')) == 1:
                        prefix = '推荐 · '
                    combo.addItem(prefix + d['name'] + ' → ' + pair[1]['name'], d['key'])
                    combo.setItemData(combo.count() - 1, '声域发送端：' + d['name'] + '\nOBS 麦克风：' + pair[1]['name'], Qt.ToolTipRole)
                else:
                    combo.addItem(d["name"] + ' · ' + description, d["key"])
                    combo.setItemData(combo.count() - 1, d["name"] + '\n' + explanation, Qt.ToolTipRole)
            matches = [i for i in range(combo.count()) if combo.itemData(i) == previous] if previous else []
            if len(matches) == 1:
                combo.setCurrentIndex(matches[0])
            elif previous:
                combo.insertItem(0, '先前选择当前不可用，请重新连接或选择设备', previous)
                combo.setItemData(0, '已保留先前设备身份，不会自动改用其他设备。', Qt.ToolTipRole)
                combo.setCurrentIndex(0)
                combo.model().item(0).setEnabled(False)
            elif combo is not self.monitor:
                combo.insertItem(0, '请选择麦克风' if direction == 'input' else '请选择输出设备', '')
                combo.setCurrentIndex(0)
            else:
                combo.setCurrentIndex(0)
        self.syncing = False
        if persist:
            self.save_device_selection()
        else:
            self.update_actions()
        self.update_output_hint()
        self.show_advanced_audio_settings(self.audio_advanced_toggle.isChecked())

    def populate_feed_routes(self):
        from .route_adapters import feed_candidates, compat_feed_candidates
        self.output_route.clear()
        if self.requires_independent_feed:
            self.output_route.addItem('请选择声域虚拟麦', None)
            self.output_route.model().item(0).setEnabled(False)
        else:
            self.output_route.addItem('本机耳机试听（不传入游戏）', None)
        if self.settings.route_mode in ('voicemeeter', 'cable') and not self.cloud:
            return
        if not self.cloud and self.hostapi.currentText() == 'Windows WASAPI':
            candidates = compat_feed_candidates if self.settings.route_mode == 'dubbing_compat' else feed_candidates
            choices = candidates(self.feed_inventory())
            if (self.requires_independent_feed and self.independent_capture_endpoints is not None
                    and self.audio_sink is None and len(choices) == 1
                    and choices[0][0]['kind'] in self.audio_sink_capabilities):
                self.audio_sink = choices[0][0]
            for spec, row in choices:
                self.output_route.addItem(('声域虚拟麦 · 兼容模式 · ' if self.settings.route_mode == 'dubbing_compat' else '声域内置虚拟声卡 · ') + row.get('name', '声域虚拟麦'), spec)
                self.output_route.setItemData(self.output_route.count()-1,
                                             '游戏 / OBS 的麦克风选择：'+row.get('name', '声域虚拟麦'), Qt.ToolTipRole)
        if self.requires_independent_feed and self.output_route.count() == 1:
            self.output_route.setItemText(0, '未检测到声域虚拟麦')
        matches = [i for i in range(self.output_route.count()) if self.output_route.itemData(i) == self.audio_sink]
        if self.audio_sink is not None and not matches:
            self.output_route.addItem('先前独立声卡当前不可用，请重新检测', self.audio_sink)
            self.output_route.model().item(self.output_route.count()-1).setEnabled(False)
            self.output_route.setCurrentIndex(self.output_route.count()-1)
        else:
            self.output_route.setCurrentIndex(matches[0] if matches else 0)

    def feed_inventory(self):
        # A Feed destination is a Windows recording endpoint. It may appear
        # after registration before PortAudio lists it, and has no stream index.
        if self.settings.route_mode == 'independent' and self.independent_capture_endpoints is not None:
            return self.independent_capture_endpoints
        return [d for d in self.devices if d.get('hostapi_name') == 'Windows WASAPI']

    def selected_feed_capture(self):
        if self.audio_sink is None or self.cloud or self.settings.route_mode not in ('independent', 'dubbing_compat') or self.hostapi.currentText() != 'Windows WASAPI':
            return None
        try:
            from .route_adapters import validate_feed_sink
            from .driver_descriptors import FEED_SINK_KIND as COMPAT_KIND
            from .voxmod_audio_descriptor import SINK_KIND as NATIVE_KIND
            kind = COMPAT_KIND if self.settings.route_mode == 'dubbing_compat' else NATIVE_KIND
            if self.audio_sink.get('kind') != kind or kind not in self.audio_sink_capabilities:
                return None
            rows = self.feed_inventory()
            if self.settings.route_mode == 'dubbing_compat':
                from .route_adapters import compat_feed_candidates
                return next((row for spec, row in compat_feed_candidates(rows) if spec == self.audio_sink), None)
            return validate_feed_sink(self.audio_sink, rows)
        except (ValueError, TypeError, KeyError):
            return None

    def feed_route_ready(self):
        return self.selected_feed_capture() is not None

    def update_output_hint(self):
        input_message = self.input_identity_message()
        self.input_identity_hint.setText(input_message)
        self.input_identity_hint.setVisible(bool(input_message))
        recommended = (not self.cloud and self.hostapi.currentText() != 'Windows WASAPI'
                       and self.hostapi.findText('Windows WASAPI') >= 0)
        self.recommended_audio_button.setVisible(recommended)
        standard = self.settings.route_mode in ('cable', 'voicemeeter') and not self.cloud
        pair = self.selected_standard_route() if standard else None
        self.copy_obs_input_button.setVisible(standard)
        self.copy_obs_input_button.setEnabled(pair is not None)
        self.auto_route_button.setText('配置变声总线与接入说明' if self.settings.route_mode == 'voicemeeter' and standard
                                       else '线路检查与接入说明' if standard else '一键配置电脑音频')
        if standard:
            from .routing import standard_route_diagnosis
            pairs = self.voicemeeter_routes() if self.settings.route_mode == 'voicemeeter' else self.cable_routes()
            status = standard_route_diagnosis(self.devices, self.settings.route_mode, pair_count=len(pairs))
            self.route_diagnostic.setText(f'当前方案：发送端 {status["render_count"]} · 录音端 {status["capture_count"]} · 成对线路 {len(pairs)}\n' + status['message'])
        else:
            self.route_diagnostic.setText('')
        self.show_advanced_audio_settings(self.audio_advanced_toggle.isChecked())
        if self.settings.route_mode == 'cable' and not self.cloud:
            if pair:
                message = f'声域发送到：{pair[0]["name"]}\nOBS 麦克风选择：{pair[1]["name"]}\n' + (
                    '变声处理已启动，实际收音需在 OBS 中确认。' if self.running else '线路已选好；点击开始变声后，这个录音端接收处理后的声音。')
                message += '\n关闭 OBS 原麦重复采集，耳机监听可选。实际收音需录制回读验证。'
            else:
                message = status['message'] + ('\n请选择一条“发送端 → OBS 麦克风”线路。' if pairs else '')
            if recommended:
                message += '\n请切换到 Windows WASAPI。'
            self.virtual_hint.setText(message)
            return
        if self.settings.route_mode == 'voicemeeter' and not self.cloud:
            if pair:
                output, capture, bus = pair
                edition = {1: 'Standard', 2: 'Banana', 3: 'Potato'}.get(self.voicemeeter_kind)
                message = f'声域发送到：{output["name"]}\n变声总线：B{bus}\nOBS 麦克风选择：{capture["name"]}\n'
                message += f'Voicemeeter {edition} 已运行。' if edition else 'Voicemeeter 运行版本尚未确认，请在快速设置中检测 / 启动。'
                message += f' 配置变声总线后，只让声域处理后的声音进入 B{bus}，避免混入原麦。\n'
                message += '变声处理中；实际收音请在 OBS 中确认。' if self.running else '线路已选好；先配置变声总线，再开始变声。实际收音请在 OBS 中测试。'
            else:
                message = status['message'] + ('\n请选择一条标有 B 总线和录音端的线路。' if pairs else '')
                if not self.voicemeeter_kind and pairs:
                    message += '\n启动已安装的 Voicemeeter 版本后刷新，可显示该版本支持的 B 总线。'
            if recommended:
                message += '\n请切换到推荐 WASAPI 模式，以核验麦克风与虚拟通道。'
            self.virtual_hint.setText(message)
            return
        if self.requires_independent_feed:
            capture = self.selected_feed_capture()
            if capture is not None:
                message = f'OBS / 游戏的麦克风选择“{capture["name"]}”。开始变声后由独立声卡发送，耳机监听可选。'
            elif self.audio_sink is not None:
                message = '所选声域线路或当前推理组件尚未就绪。请重新检测并查看声卡诊断。'
            else:
                message = '请先打开「安装 / 检测声域声卡」查看驱动状态，再选择已检测到的声域虚拟麦。'
            self.virtual_hint.setText(message)
            return
        if self.audio_sink is not None:
            captures = [d for d in self.devices if d.get('endpoint_id') == self.audio_sink.get('capture_endpoint_id')
                        and d.get('hostapi_name') == self.hostapi.currentText() and d.get('endpoint_flow') == 1]
            capture_name = captures[0].get('name', '声域虚拟麦') if len(captures) == 1 else '声域虚拟麦'
            route_title = '声域虚拟麦 · 兼容模式' if self.settings.route_mode == 'dubbing_compat' else '声域内置虚拟声卡'
            self.virtual_hint.setText(f'{route_title}：游戏 / OBS 的麦克风请选择“{capture_name}”。正在等待应用打开捕获；提交数据不代表已送达。\n'
                                     + ('音频通道已识别；开始时会再次检查声卡。' if self.feed_route_ready()
                                        else '请切换到推荐 WASAPI 模式并选择实体麦克风，再一键配置。' if recommended
                                        else '线路或当前推理组件尚未准备，请重新检测、安装独立声卡或更新组件。'))
            return
        from .routing import endpoint_kind, route_bus
        output = self.selected_audio_device(self.output, 'output')
        if output is None:
            message = '先前选择的输出设备当前不可用，请重新连接或明确选择另一设备。' if self.output.currentData() else '请选择输出设备；类型待确认的设备仍可手动选择。'
        elif endpoint_kind(output) == 'unknown':
            _, message = self.audio_identity_description(output)
            message += ' 当前输出可手动本机试听；自动音频配置只使用已核验的硬件和虚拟线路。'
        elif endpoint_kind(output) == 'physical':
            message = '当前为本机耳机试听，游戏不会收到变声。用于游戏或直播时，请点击“一键音频配置”安装并选择声域虚拟麦。'
        elif output.get('family') in ('voicemeeter', 'vbcable'):
            family, group = output.get('family'), output.get('hardware_group')
            bus = route_bus(output, 'render')
            peers = [d for d in self.devices if group and d.get('hardware_group') == group
                     and d.get('hostapi_name') == output.get('hostapi_name') and d.get('family') == family
                     and endpoint_kind(d) == 'virtual' and d.get('endpoint_id') and d.get('endpoint_flow') == 1
                     and d.get('endpoint_state') == 1 and d.get('max_input_channels', 0) > 0
                     and (family != 'voicemeeter' or bus and route_bus(d, 'capture') == bus)]
            if family == 'voicemeeter' and not bus:
                message = '当前 Voicemeeter 端口的总线线路未验证，请在音频快速设置中选择已确认的总线端口。'
            elif len(peers) != 1:
                message = '尚未唯一确认此虚拟输出对应的录音端，请重新检测或打开音频快速设置。'
            else:
                message = f"游戏 / OBS 麦克风请选择 {peers[0]['name']}。"
                if family == 'voicemeeter':
                    message += f' Voicemeeter 必须运行并开启 B{bus} 总线。'
                message += '\n本地试听：在③耳机监听中选择实体耳机；关闭监听时不会在耳机里听见变声。'
        else:
            message = '当前输出是已识别的虚拟设备，对应的游戏录音端尚未验证，请手动确认录音端。'
        if recommended:
            message += '\n当前是兼容音频引擎；使用声域内置虚拟声卡，请先切换到推荐 WASAPI 模式并选择实体麦克风。'
        self.virtual_hint.setText(message)
        self.virtual_hint.setObjectName("muted")

    def populate_accelerators(self):
        if self.cloud:
            self.syncing = True
            self.device_choice.clear()
            self.device_choice.addItem("由云端分配处理设备", -1)
            self.device_choice.setEnabled(False)
            self.component_choice.setEnabled(False)
            self.settings.device_index = -1
            self.gpu_label.setText("使用加密云端处理，本机无需安装显卡推理组件。")
            self.syncing = False
            return
        choice = self.component_choice.currentData()
        self.syncing = True
        self.device_choice.clear()
        self.device_choice.addItem("自动选择设备", -1)
        backend = "directml" if choice == "directml" else "cuda" if choice in {"cuda11", "cuda12", "cuda13"} else None
        for item in self.accelerators:
            if backend is None or item["backend"] == backend:
                self.device_choice.addItem(item["name"] + " · " + item["backend"], item["index"])
        if choice in {"auto", "cpu"}:
            self.settings.device_index = -1
            self.device_choice.setEnabled(False)
        else:
            self.device_choice.setEnabled(not self.running and not self.loading)
            match = self.device_choice.findData(self.settings.device_index)
            self.device_choice.setCurrentIndex(max(0, match))
        self.syncing = False
        self.gpu_label.setText(("检测到：" + "、".join(item["name"] + ' · ' + item['backend'] for item in self.accelerators)
            if self.accelerators else "未检测到可用显卡环境；可准备组件后重新检测。") +
            '\n设备检测不代表模型正在使用该显卡，开始变声后显示实际执行后端。')

    def refresh_component_choices(self):
        if self.cloud:
            return
        available = {c.id for c in self.registry.components if c.available}
        titles = {'auto': '自动选择', 'cpu': 'CPU',
                  'directml': '通用显卡 · NVIDIA / AMD / Intel · DirectML',
                  'cuda11': 'NVIDIA · CUDA 11', 'cuda12': 'NVIDIA · CUDA 12', 'cuda13': 'NVIDIA · CUDA 13 · 推荐'}
        for index in range(self.component_choice.count()):
            family = self.component_choice.itemData(index)
            ready = family == 'auto' or family in available
            self.component_choice.setItemText(index, titles.get(family, family) + ('' if ready else ' · 未准备'))
            self.component_choice.model().item(index).setEnabled(ready)
            self.component_choice.setItemData(index, '' if ready else
                '此运行环境未安装或未通过完整性检查。请先准备对应组件，或选择自动选择。', Qt.ToolTipRole)

    def component_changed(self):
        if self.syncing or self.cloud:
            return
        self.settings.component = self.component_choice.currentData()
        self.settings.device_index = -1
        self.populate_accelerators()
        self.store.save(self.settings)
        self.probe()

    def save_device_selection(self):
        if self.syncing or self.running or self.loading or self.stopping or self.route_checking:
            return
        self.settings.hostapi = self.hostapi.currentText() or self.settings.hostapi
        self.settings.input_key = self.mic.currentData() or ""
        self.settings.output_key = '' if self.requires_independent_feed else self.output.currentData() or ''
        self.settings.monitor_key = self.monitor.currentData() or ""
        self.audio_sink = None if self.settings.route_mode in ('voicemeeter', 'cable') and not self.cloud else self.output_route.currentData()
        if not self.cloud and not (isinstance(self.audio_sink, dict) and self.audio_sink.get('invalid_saved_route')):
            self.store.save_audio_sink(self.audio_sink)
        if hasattr(self, "device_choice"):
            self.settings.device_index = self.device_choice.currentData() if self.device_choice.currentData() is not None else -1
        self.store.save(self.settings)
        self.update_output_hint()
        self.update_actions()

    def update_actions(self):
        if not hasattr(self, "start_button"):
            return
        preparing = getattr(self, 'resource_dialog', None) is not None
        needs_resources = self.runtime_resources_required()
        scene_busy = hasattr(self, 'device_scenes') and self.device_scenes.state['busy']
        importing = bool(getattr(getattr(self, 'personal', None), 'busy', False))
        active = self.running or self.loading or self.stopping or self.probing or self.route_checking or preparing or scene_busy or importing
        tuning_ready = not (self.loading or self.stopping or self.route_checking or preparing or scene_busy)
        self.rms_mix.setEnabled(self.entitlements.feature('advanced_tuning') and tuning_ready)
        self.output_gain.setEnabled(tuning_ready)
        self.pitch_protection.setEnabled(not active)
        self.tail_protection.setEnabled(not active)
        self.content_context.setEnabled(not active)
        self.hum_filter.setEnabled(not (active or self.cloud or self.local))
        self.index_rate.setEnabled(tuning_ready and self.has_voice_index())
        if self.noise_rack_panel is not None:
            self.noise_rack_panel.select_input(self.settings.input_key)
            self.noise_rack_panel.set_state(self.running, self.input_noise.isChecked(),
                self.loading or self.stopping or self.probing or self.route_checking or preparing)
        selected_input = self.selected_audio_device(self.mic, 'input')
        selected_output = self.selected_audio_device(self.output, 'output')
        monitor_ready = not self.monitor.currentData() or self.selected_audio_device(self.monitor, 'output') is not None
        output_ready = (self.feed_route_ready() and self.selectable_input(selected_input)
                        if self.requires_independent_feed or self.audio_sink is not None else selected_output is not None)
        if self.settings.route_mode in ('voicemeeter', 'cable') and not self.cloud:
            output_ready = output_ready and self.audio_sink is None and self.selectable_input(selected_input)
        ready = self.model_ready(self.selected) and self.entitlements.model(self.selected.id) and bool(selected_input and output_ready and monitor_ready)
        missing_cuda = (not self.cloud and self.settings.component in {'cuda11', 'cuda12', 'cuda13'}
                        and not any(c.id == self.settings.component and c.available for c in self.registry.components))
        # Open-source build: no account state is required before starting.
        self.start_button.setText("正在停止…" if self.stopping else '检查音频通道…' if self.route_checking else "正在准备音色…" if self.loading else "变声已启动" if self.running else "开始变声" if self.model_ready(self.selected) else "云端音色待准备" if self.cloud else "模型尚未准备")
        if needs_resources and not (self.running or self.loading or self.stopping):
            self.start_button.setText("正在准备运行环境…" if preparing else "准备运行环境")
        if missing_cuda and not active:
            self.start_button.setText('请先准备 CUDA 组件')
        self.start_button.setEnabled(not active and (ready or needs_resources) and not self.probing and not missing_cuda)
        self.global_start_button.setText(self.start_button.text())
        self.global_start_button.setEnabled(self.start_button.isEnabled())
        for button in [self.stop_button, self.global_stop_button]:
            button.setText("暂停资源准备" if preparing else "正在停止…" if self.stopping else '取消通道检查' if self.route_checking else "取消检测" if self.probing else "取消加载" if self.loading else "停止变声")
            button.setEnabled(active and not self.stopping and not scene_busy)
        self.refresh_button.setEnabled(not active and not self.probing)
        for control in [self.route_mode, self.hostapi, self.mic, self.output_route, self.output, self.monitor, self.profile, self.component_choice, self.auto_route_button, self.recommended_audio_button, *self.configure_buttons]:
            managed_by_cloud = self.cloud and (control in self.configure_buttons or control in (self.component_choice, self.profile))
            control.setEnabled(not active and not self.probing and not managed_by_cloud)
        self.output.setEnabled(not active and self.audio_sink is None and not self.requires_independent_feed)
        self.output_route.setEnabled(not active and not self.cloud and (
            not self.requires_independent_feed or any(self.output_route.model().item(i).isEnabled()
                                                     for i in range(self.output_route.count()))))
        self.auto_route_button.setEnabled(not active and self.verified_physical_input(selected_input))
        self.auto_route_button.setToolTip('只为已核验的实体麦克风配置音频线路。' if self.verified_physical_input(selected_input)
                                         else '一键配置需要已确认的实体麦克风；类型待确认的输入仍可手动本机试听，详情见麦克风下方提示。')
        self.device_choice.setEnabled(not self.cloud and not active and not self.probing and self.settings.component not in {"auto", "cpu"})
        self.gpu_activity_diagnostics.setEnabled(not active and not (self.cloud or self.local))
        for control in [self.pitch, self.input_noise, self.output_noise]:
            control.setEnabled(not self.loading and not self.stopping and not scene_busy)
        self.update_denoise_controls()
        if not active:
            if self.cloud:
                self.action_note.setText("请检测服务或选择云端已准备的音色。" if not self.model_ready(self.selected) else "选择音频设备后即可开始云端变声。")
            elif self.local:
                self.action_note.setText('请先下载当前音色。' if not self.selected.installed else '选择音频设备后即可开始本地变声。')
            else:
                self.action_note.setText("请先到音色库下载当前音色。" if not self.selected.installed else "选择音频设备后即可开始。")
            if self.mic.currentData() and selected_input is None:
                self.action_note.setText('先前选择的麦克风当前不可用，已保留原选择。请重新连接或明确选择另一支麦克风。')
            elif self.requires_independent_feed and not self.feed_route_ready():
                self.action_note.setText('请在线路配置中检测并选用声域虚拟麦。')
            elif self.audio_sink is not None and not self.feed_route_ready():
                self.action_note.setText('独立声卡线路或当前组件尚未准备。请重新检测或打开一键音频配置，不会自动切换输出。')
            elif self.audio_sink is None and self.output.currentData() and selected_output is None:
                self.action_note.setText('先前选择的输出当前不可用，已保留原选择。请重新连接或明确选择另一设备。')
            elif self.settings.route_mode in ('voicemeeter', 'cable') and not self.cloud and selected_output is None:
                self.action_note.setText('第三方声卡方案已选定。请选择配对的播放输入，或打开一键音频配置。')
            if needs_resources:
                self.action_note.setText('请先准备运行环境；首次需联网下载显卡依赖和公共底模，可选择其他磁盘，支持暂停后继续。')
            elif missing_cuda:
                self.action_note.setText('所选 CUDA 专用环境尚未准备。请在设备设置中准备对应组件，或选择“自动选择”使用已有显卡环境。')
        if getattr(self, 'natural_mode', None):
            self.natural_mode.sync_controls()
        if getattr(self, 'library_ear_return', None):
            self.library_ear_return.sync_controls()
        if getattr(self, 'speaker_focus', None):
            self.speaker_focus.sync_controls()
        from .liquid_ui import sync_surface
        sync_surface(self)

    def select_content_context(self, seconds):
        index = self.content_context.findData(seconds)
        if index < 0:
            custom = self.content_context.findText('咬字清晰度 · 自定义')
            if custom >= 0:
                self.content_context.removeItem(custom)
            self.content_context.addItem('咬字清晰度 · 自定义', seconds)
            index = self.content_context.count()-1
        self.content_context.setCurrentIndex(index)

    def has_voice_index(self):
        return bool(not (self.cloud or self.local) and self.selected.index
                    and Path(self.selected.index).is_file()
                    and self.entitlements.feature('advanced_tuning'))

    def apply_latency_profile(self):
        if self.syncing or not self.profile.isEnabled():
            return
        from .quality_settings import with_latency
        value = with_latency(self.settings, round(self.profile.currentData()*1000))
        self.settings.crossfade_time = value.crossfade_time
        self.select_content_context(value.extra_time)
        self.parameter_timer.stop()
        self.commit_parameters()

    def apply_hum_filter(self):
        if self.syncing or not self.hum_filter.isEnabled():
            return
        self.settings.hum_filter = self.hum_filter.currentData()
        self.store.save(self.settings)

    def collect_settings(self):
        self.normalize_free_denoise()
        self.settings.pitch = self.pitch.value()
        self.settings.formant = self.formant.value()
        self.settings.rms_mix_rate = self.rms_mix.value()
        self.settings.output_gain_db = self.output_gain.value()
        self.settings.pitch_protection = self.pitch_protection.currentData()
        self.settings.tail_protection = self.tail_protection.isChecked()
        self.settings.extra_time = self.content_context.currentData()
        self.settings.index_rate = self.index_rate.value() if self.has_voice_index() else 0
        self.settings.hum_filter = self.hum_filter.currentData()
        self.settings.denoise_strength = self.denoise_strength.value()/100
        self.settings.input_denoise = self.input_noise.isChecked()
        self.settings.output_denoise = self.output_noise.isChecked()
        self.settings.block_time = self.profile.currentData()
        return self.settings.validate(self.entitlements)

    def schedule_parameters(self):
        if not self.syncing:
            self.parameter_timer.start(180)

    def active_runtime_settings(self):
        values = runtime_settings(self.settings, include_output_gain=not (self.cloud or self.local),
                                  include_quality_controls=not (self.cloud or self.local))
        if self.library_ear_return.standalone_key:
            values.update(output_key=self.library_ear_return.standalone_key, monitor_key='')
        return values

    def commit_parameters(self):
        if getattr(self, 'natural_mode', None) and self.natural_mode.selected:
            return
        if hasattr(self, 'device_scenes') and self.device_scenes.state['busy']:
            return
        try:
            self.store.save(self.collect_settings())
            if self.running:
                self.bridge.send({"command": "parameters", "settings": self.active_runtime_settings()})
            self.update_actions()
        except Exception as exc:
            self.show_error(str(exc))

    def change_noise_rack(self, config):
        if getattr(self, 'natural_mode', None) and self.natural_mode.selected:
            return
        if self.running:
            self.bridge.send(dict(command='noise_rack', config=config))
        self.update_actions()

    def calibrate_noise_rack(self):
        if getattr(self, 'natural_mode', None) and self.natural_mode.selected:
            return
        if self.running and self.noise_rack_panel is not None:
            self.noise_rack_panel.hint.setText('测量中，请保持安静约 4 秒；检测到人声会取消，不保存录音。')
            self.bridge.send(dict(command='noise_calibrate'))

    def reset_tuning(self):
        self.pitch.set_value(0)
        self.formant.set_value(0)
        self.index_rate.set_value(.35 if self.has_voice_index() else 0)
        self.denoise_strength.set_value(75)
        self.settings.rms_mix_rate = 1
        self.rms_mix.set_value(1)
        self.output_gain.set_value(0)
        if not (self.running or self.loading or self.stopping):
            self.pitch_protection.setCurrentIndex(0)
            self.tail_protection.setChecked(True)
            # Keep the selected inference context, just like the block size.
            # Resetting tuning must not silently disable clear articulation.
        self.schedule_parameters()

    def apply_voice_direction(self, direction):
        """Explicit starter choices; never infer the user's voice or change routing."""
        if (self.running or self.loading or self.stopping or self.probing or self.route_checking
                or self.resource_dialog is not None):
            raise ValueError('请先停止变声并完成设备检测，再选择变声方向。')
        choices = {'male_to_female': ('rvc_1e06a35d8669464f72e4', 12),
                   'female_to_male': ('free_male', -12),
                   'original_pitch': (self.selected.id, 0)}
        if direction not in choices:
            raise ValueError('变声方向无效。')
        model_id, pitch = choices[direction]
        from .personal_voices import is_personal
        if is_personal(self.selected.id):
            if self.selected.version == 'xvc':
                raise ValueError('参考音色会自动适配音高。')
            model_id = self.selected.id
            pitch = {'male_to_female': 10, 'female_to_male': -10, 'original_pitch': 0}[direction]
            if not self.model_ready(self.selected):
                raise ValueError('导入模型已移除，请重新添加。')
        model = next((m for m in self.models if m.id == model_id), None)
        if (model is None or not self.model_ready(model)) and not self.cloud:
            starter = {'male_to_female': ('rvc_0b26f0d3050200b28f36', 10),
                       'female_to_male': ('rvc_ff9290ae9a9674d23459', -10)}
            model_id, pitch = starter.get(direction, (model_id, pitch))
            model = next((m for m in self.models if m.id == model_id), None)
        if model is None or not self.model_ready(model) or not self.entitlements.model(model_id):
            raise ValueError('推荐音色尚未准备，请先在音色库导入对应模型。')
        from dataclasses import replace
        value = replace(self.collect_settings(), model_id=model_id, pitch=pitch,
                        index_rate=self.index_rate.value() if model.index and Path(model.index).is_file() else 0)
        value.validate(self.entitlements)
        self.store.save(value)
        self.parameter_timer.stop()
        self.stop_preview()
        self.settings, self.selected = value, model
        if self.natural_mode.selected:
            self.natural_mode.choose('library')
        self.syncing = True
        try:
            self.pitch.set_value(pitch)
            self.index_rate.set_value(value.index_rate)
        finally:
            self.syncing = False
        self.refresh_selected()
        self.show_page(0)
        self.action_note.setText(f'已选择 {model.name}，音调 {pitch:+g} 半音。请按自己的原声微调；这只是变声起点。')

    def apply_workstation_quality(self, *, lightweight=False):
        if (self.running or self.loading or self.stopping or self.probing or self.route_checking
                or self.resource_dialog is not None):
            raise ValueError('请先停止变声并完成检测，再应用性能设置。')
        if self.cloud or self.local:
            raise ValueError('当前推理内核不支持本地效果优先设置。')
        # An explicit CUDA choice must be ready; never silently select CPU.
        self.registry.select('auto' if lightweight else 'cuda13', [a['name'] for a in self.accelerators])
        from .quality_settings import workstation_settings, with_latency
        if lightweight:
            from dataclasses import replace
            base = replace(self.collect_settings(), component='auto', device_index=-1,
                           inference_precision='float32')
            value = with_latency(base, 120)
        else:
            value = workstation_settings(self.collect_settings())
        self.store.save(value)
        self.parameter_timer.stop()
        self.settings = value
        self.syncing = True
        try:
            self.select_content_context(value.extra_time)
            self.profile.setCurrentIndex(self.profile.findData(value.block_time))
            self.component_choice.setCurrentIndex(self.component_choice.findData(value.component))
        finally:
            self.syncing = False
        self.populate_accelerators()
        self.update_actions()
        if lightweight:
            self.action_note.setText('已启用自动选择和轻量档。原音色、音调与音频线路保持不变。')
        else:
            self.action_note.setText('已启用 NVIDIA CUDA、FP32 全精度、1.5 秒语音上下文和 RMVPE。原音色、音调与音频线路保持不变。')

    def toggle_start(self):
        if getattr(getattr(self, 'personal', None), 'busy', False):
            return
        if getattr(getattr(self, 'speaker_focus', None), 'busy', False):
            return
        if hasattr(self, 'device_scenes') and self.device_scenes.state['busy']:
            return
        self.stop_preview()
        if self.running or self.loading or self.stopping or self.probing or self.route_checking or getattr(self, 'resource_dialog', None) is not None:
            self.stop()
            return
        if getattr(self, 'natural_mode', None) and self.natural_mode.selected:
            self.natural_mode.start()
            return
        if self.runtime_resources_required():
            self.prepare_runtime_resources()
            return
        if not self.start_button.isEnabled():
            return
        self.last_run_error = ''
        output = self.selected_audio_device(self.output, 'output')
        if self.selected_audio_device(self.mic, 'input') is None or (output is None and self.audio_sink is None):
            self.update_actions()
            return
        if not self.cloud:
            if self.audio_sink is not None:
                self.begin_route_check()
                return
            from .routing import endpoint_kind
            if self.settings.route_mode == 'cable' or endpoint_kind(output) == 'virtual' and output.get('family') == 'voicemeeter':
                self.begin_route_check()
                return
        self.start_voice()

    def begin_route_check(self):
        from .audio_setup_ui import RouteCheck
        if self.route_check is not None:return
        if self.settings.route_mode == 'voicemeeter' and not self.voicemeeter_kind:
            self.show_audio_setup(reason='Voicemeeter 运行版本尚未确认，请选择已安装的版本并启动；不会默认改用 Standard 或其他 B 总线。')
            return
        output_device = self.selected_audio_device(self.output, 'output')
        if output_device is None and self.audio_sink is None:
            self.update_actions()
            self.show_error('所选输出设备当前不可用，请重新连接或明确选择另一设备。')
            return
        self.route_request_id += 1
        request_id = self.route_request_id
        self.route_checking = True
        state = {}
        signature = (self.mic.currentData(),self.output.currentData(),self.monitor.currentData(),self.hostapi.currentText(),self.selected.id, json.dumps(self.audio_sink, sort_keys=True), self.settings.route_mode)
        selected_route = {'audio_sink': dict(self.audio_sink)} if self.audio_sink is not None else dict(output_device)
        if self.settings.route_mode == 'voicemeeter':
            pair = next((row for row in self.voicemeeter_routes() if row[0].get('key') == output_device.get('key')), None)
            if pair is None:
                self.route_checking = False
                self.show_error('Voicemeeter 播放与录音端未匹配，请重新检测并配置。')
                return
            selected_route.update(route_mode='voicemeeter', capture_id=pair[1].get('id') or pair[1].get('endpoint_id'),
                                  voicemeeter_kind=self.voicemeeter_kind)
        elif self.settings.route_mode == 'cable':
            pair = next((row for row in self.cable_routes() if row[0].get('key') == output_device.get('key')), None)
            if pair is None:
                self.route_checking = False
                self.update_actions()
                self.show_error('VB-CABLE 播放与录音端未匹配，请重新检测并配置。')
                return
            selected_route.update(route_mode='cable', capture_id=pair[1]['id'])
        thread = RouteCheck(selected_route,self)
        self.route_check = thread
        thread.result.connect(state.update)
        def finished():
            if self.route_check is thread:self.route_check=None
            thread.deleteLater()
            cancelled = request_id != self.route_request_id
            self.route_checking=False
            self.stopping=False
            self.update_actions()
            if cancelled:
                self.action_note.setText('已取消音频通道检查。')
                if self.switch_target:
                    target,self.switch_target=self.switch_target,None
                    self.select_model(target)
            elif signature != (self.mic.currentData(),self.output.currentData(),self.monitor.currentData(),self.hostapi.currentText(),self.selected.id,json.dumps(self.audio_sink, sort_keys=True),self.settings.route_mode):
                self.show_error('音频设备或音色已变化，请再次点击开始变声检查新的通道。')
            elif state.get('ready'):
                if self.settings.route_mode == 'voicemeeter' and state.get('voicemeeter_kind') in (1, 2, 3):
                    self.voicemeeter_kind = state['voicemeeter_kind']
                self.start_voice()
            else:
                message=state.get('message') or '音频通道暂未准备，请应用一键音频配置。'
                self.add_log('音频通道：'+message)
                self.action_note.setText(message)
                self.show_audio_setup(reason=message)
        thread.finished.connect(finished)
        self.update_actions()
        self.action_note.setText('正在核验独立虚拟麦硬件身份，可随时取消。' if self.audio_sink is not None else '正在检查 VB-CABLE 播放与录音端，可随时取消。' if self.settings.route_mode == 'cable' else '正在检查 Voicemeeter 实际版本与可用总线，可随时取消。')
        thread.start()

    def start_voice(self):
        if getattr(getattr(self, 'speaker_focus', None), 'busy', False):
            return
        if hasattr(self, 'device_scenes') and self.device_scenes.state['busy']:
            return
        if self.runtime_resources_required():
            self.prepare_runtime_resources()
            return
        try:
            self.last_run_error = ''
            require_model(self.entitlements, self.selected)
            selected_input = self.selected_audio_device(self.mic, 'input')
            standalone = self.library_ear_return.standalone_key
            if standalone:
                if not self.library_ear_return.can_listen_locally():
                    raise ValueError('本机耳返需要已确认的实体麦克风。')
            elif self.requires_independent_feed:
                if not self.feed_route_ready():
                    raise ValueError('声域独立线路未就绪，请在线路配置中检测并选用声域虚拟麦。')
                if not self.selectable_input(selected_input):
                    raise ValueError('声域独立线路需要使用已确认的实体麦克风。')
            if selected_input is None or (not standalone and self.audio_sink is None and self.selected_audio_device(self.output, 'output') is None):
                raise ValueError('所选音频设备当前不可用，请重新连接或明确选择设备后再开始。')
            if not standalone and self.audio_sink is not None and not self.feed_route_ready():
                raise ValueError('当前组件或独立声卡线路不支持 Feed，请更新组件并重新检测；没有改用其他播放设备。')
            if not standalone and self.settings.route_mode in ('voicemeeter', 'cable') and not self.cloud:
                if self.audio_sink is not None or not self.selectable_input(selected_input):
                    raise ValueError('第三方声卡方案需要已核验的实体麦克风与匹配的虚拟输出，请重新配置。')
            self.collect_settings()
            component = self.registry.select(self.settings.component, [a["name"] for a in self.accelerators])
            focus = getattr(self, 'speaker_focus', None)
            require_focus = bool(focus and focus.requested())
            if require_focus and not getattr(component, 'source_development', False):
                raise ValueError('当前组件不支持“只听我说”，请切回本地源码引擎。')
            if not self.cloud and not (self.registry.assets / "hubert_base/config.json").is_file():
                raise FileNotFoundError("公共底模未准备，请在设置中定位 assets 目录")
            self.loading = True
            self.startup_started = time.monotonic()
            self.startup_message = "正在建立加密音频连接" if self.cloud else "正在启动本地推理进程"
            self.update_actions()
            request = {"command": "start", "settings": self.active_runtime_settings()}
            if not (self.cloud or self.local):
                request['runtime_component'] = component.id
                request['gpu_activity_diagnostics'] = self.gpu_activity_diagnostics.isChecked()
            if require_focus:
                request['speaker_focus'] = True
            elif self.noise_rack_panel is not None:
                external_compat = ((app_root()/'data/compat-test.json').is_file()
                    and (app_root()/'worker-support/entry.py').is_file())
                if (not getattr(component, 'packaged_test_worker', False)
                        and not getattr(component, 'source_development', False) and not external_compat):
                    raise ValueError('环境降噪增强需要本版内置的测试组件')
                request['noise_rack'] = self.noise_rack_panel.payload()
            if standalone:
                request['monitor_only'] = True
            elif self.audio_sink is not None:
                from .route_adapters import normalize_feed_sink
                request['audio_sink'] = normalize_feed_sink(self.audio_sink)
            if not self.cloud:
                request["asset_root"] = str(self.registry.assets)
            self.bridge.request(component, request)
        except Exception as exc:
            self.loading = False
            self.last_run_error = str(exc)
            self.show_error(str(exc))

    def stop(self, *, for_enrollment=False):
        if not for_enrollment and getattr(getattr(self, 'speaker_focus', None), 'busy', False):
            self.speaker_focus.dispatch('cancel')
            return
        if getattr(self, 'natural_mode', None) and self.natural_mode.active:
            self.natural_mode.stop()
            return
        if getattr(self, 'resource_dialog', None) is not None:
            self.resource_dialog.reject()
            return
        if self.stopping:
            return
        if self.route_check is not None:
            self.route_request_id += 1
            self.route_checking=False
            self.stopping=True
            self.route_check.requestInterruption()
            self.update_actions()
            self.action_note.setText('正在取消通道检查…')
            return
        if self.probing or self.running or self.loading or self.bridge.state in {"probing", "loading", "running"}:
            self.stopping = True
            self.bridge.stop()
            self.status_badge.setText("正在停止…")
            self.action_note.setText("正在取消设备检测…" if self.probing else "正在释放音频设备；加载中的进程会立即取消。")
            self.update_actions()

    def update_startup_status(self):
        if (self.loading or self.probing) and not self.stopping:
            elapsed = int(time.monotonic() - self.startup_started)
            self.action_note.setText(f"{self.startup_message}\n已等待 {elapsed} 秒 · 首次启动需要预热，可随时取消。")

    def on_bridge_failed(self, message):
        self.probing = self.loading = self.running = self.stopping = False
        self.library_ear_return.reset()
        if getattr(self, 'speaker_focus', None):
            self.speaker_focus.on_idle({})
        self.last_run_error = message
        self.switch_target = None
        self.show_error(message)
        self.update_actions()

    def toggle_record(self):
        if getattr(self, 'natural_mode', None) and self.natural_mode.selected:
            self.show_notice('自然女声当前只做实时输出，不保存麦克风录音。')
            return
        if not self.entitlements.feature("recording"):
            self.show_page(2)
            return
        if not self.running:
            self.show_notice("请先开始变声，再录制处理后的声音")
            return
        if self.recording:
            self.bridge.send({"command": "record", "path": ""})
            return
        path, _ = QFileDialog.getSaveFileName(self, "保存变声录音", str(Path.home() / f"变声录音_{time.strftime('%Y%m%d_%H%M%S')}.wav"), "WAV 音频 (*.wav)")
        if path:
            self.bridge.send({"command": "record", "path": path})

    def toggle_ear_return(self):
        if getattr(getattr(self, 'speaker_focus', None), 'busy', False):
            return False
        if self.natural_mode.selected:
            return self.natural_mode.toggle_monitor()
        return self.library_ear_return.toggle()

    def save_preset(self):
        if not self.entitlements.feature("presets"):
            self.show_page(2)
            return
        name, accepted = QInputDialog.getText(self, "保存个人预设", "预设名称")
        if accepted:
            try:
                self.store.save_preset(name, self.collect_settings(), self.entitlements)
                self.refresh_presets()
                self.add_log("已保存预设：" + name)
            except Exception as exc:
                self.show_error(str(exc))

    def refresh_presets(self):
        self.preset_choice.clear()
        self.preset_choice.addItems(list(self.store.presets()))
        if self.preset_choice.count() == 0:
            self.preset_choice.addItem("还没有个人预设")

    def apply_preset(self):
        if not self.entitlements.feature("presets"):
            self.show_page(2)
            return
        if self.running or self.loading or self.stopping or self.probing or self.route_checking:
            self.show_error("请先停止变声再应用预设")
            return
        preset = self.store.presets().get(self.preset_choice.currentText())
        if not preset:
            return
        try:
            values = dict(preset)
            for key in ('route_mode', 'input_key', 'output_key', 'monitor_key', 'hostapi'):
                values[key] = getattr(self.settings, key)
            value = AudioSettings(**values).validate(self.entitlements)
            model = next(m for m in self.models if m.id == value.model_id)
            if not self.entitlements.model(model.id):
                raise PermissionError("预设中的音色无法使用")
            self.settings, self.selected = value, model
            if self.natural_mode.selected or model.version == 'xvc':
                self.natural_mode.choose('natural' if model.version == 'xvc' else 'library')
            self.syncing = True
            self.pitch.set_value(value.pitch)
            self.formant.set_value(value.formant)
            self.rms_mix.set_value(value.rms_mix_rate)
            self.output_gain.set_value(value.output_gain_db)
            self.pitch_protection.setCurrentIndex(max(0, self.pitch_protection.findData(value.pitch_protection)))
            self.tail_protection.setChecked(value.tail_protection)
            self.select_content_context(value.extra_time)
            if not self.has_voice_index():
                self.settings.index_rate = 0
            self.index_rate.set_value(self.settings.index_rate)
            self.hum_filter.setCurrentIndex(self.hum_filter.findData(value.hum_filter))
            self.denoise_strength.set_value(value.denoise_strength*100)
            self.input_noise.setChecked(value.input_denoise)
            self.output_noise.setChecked(value.output_denoise)
            self.profile.setCurrentIndex(min(range(self.profile.count()), key=lambda i: abs(self.profile.itemData(i) - value.block_time)))
            self.component_choice.setCurrentIndex(max(0, self.component_choice.findData(value.component)))
            self.hostapi.setCurrentText(value.hostapi)
            self.syncing = False
            self.populate_devices()
            self.populate_accelerators()
            self.refresh_selected()
            self.store.save(self.settings)
            self.show_page(0)
        except Exception as exc:
            self.syncing = False
            self.show_error(str(exc))

    def locate_component(self, component_id):
        if self.cloud:
            self.show_error("处理设备由云端分配，无需定位本地运行组件。")
            return
        root = QFileDialog.getExistingDirectory(self, "选择包含 runtime 的解包目录")
        if root:
            try:
                self.registry.save_root(component_id, Path(root))
                self.runtime_labels[component_id].setText("已准备")
                self.refresh_component_choices()
                self.add_log("运行组件路径已更新")
                self.probe()
            except Exception as exc:
                self.show_error(str(exc))

    def runtime_resources_required(self):
        check = getattr(self.registry, 'resources_required', None)
        return bool(not self.cloud and check and check())

    def prepare_runtime_resources(self):
        if self.cloud or self.running or self.loading or self.probing or self.stopping or self.route_checking:
            return
        if getattr(self, 'resource_dialog', None) is not None:
            self.resource_dialog.show()
            self.resource_dialog.raise_()
            self.resource_dialog.activateWindow()
            return
        from .resource_preparation import ResourcePreparationDialog
        dialog = ResourcePreparationDialog(self.registry, self)
        self.resource_dialog = dialog
        state = {'ready': False}
        dialog.resources_ready.connect(lambda: state.update(ready=True))
        def finished():
            if self.resource_dialog is dialog:
                self.resource_dialog = None
            dialog.deleteLater()
            for component in self.registry.components:
                if component.id in self.runtime_labels:
                    self.runtime_labels[component.id].setText('已准备' if component.available else '未准备')
            self.refresh_component_choices()
            self.update_actions()
            if state['ready']:
                self.add_log('本地运行资源已完整校验，重新检测设备。')
                QTimer.singleShot(0, self.probe)
        dialog.finished.connect(finished)
        dialog.show()
        self.update_actions()

    def locate_assets(self):
        if self.cloud:
            self.show_error("云端版无需公共底模，模型不会下载到本机。")
            return
        root = QFileDialog.getExistingDirectory(self, "选择公共 assets 目录")
        if root:
            try:
                self.registry.save_assets(Path(root))
                self.add_log("公共底模目录已更新")
            except Exception as exc:
                self.show_error(str(exc))

    def export_diagnostics(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出运行诊断", str(Path.home() / "SonaFerry-诊断.json"), "JSON 文件 (*.json)")
        if path:
            data = {"app_version": installed_version(), "probe": self.probe_result, "components": [{"id": c.id, "available": c.available} for c in self.registry.components], "state": "stopping" if self.stopping else "loading" if self.loading else "running" if self.running else "idle", "inference_execution": getattr(self, 'last_inference_execution', None), "messages": self.logs[-60:]}
            data['audio_health'] = getattr(self, 'last_audio_health', {})
            data['quality_settings'] = dict(pitch_protection=self.settings.pitch_protection,
                                            tail_protection=self.settings.tail_protection,
                                            past_context_seconds=self.settings.extra_time)
            Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            self.add_log("诊断已导出，不包含原始语音或账号信息")

    def show_routing_guide(self):
        self.show_audio_setup()

    def show_error(self, message):
        self.action_note.setText(message)
        if not (self.loading or self.running or self.stopping):
            self.status_badge.setText("需要处理")
        self.add_log("提示：" + message)
        self.update_actions()
        self.action_note.setText(message)
        self.footer_label.setText(message)
        if not message.startswith(('正在停止', '请先停止', '下载已暂停')) and any(
                word in message for word in ('失败', '报错', '错误', '异常', '无法', '未找到', '配置未完成', '设备', '超时', '声卡')):
            self.offer_support(message)

    def show_notice(self, text):
        QMessageBox.information(self, PRODUCT_NAME, text)

    def add_log(self, message):
        text = time.strftime("%H:%M:%S") + "  " + message
        self.logs.append(text)
        self.logs = self.logs[-120:]
        self.log_view.setPlainText("\n".join(self.logs))
        self.log_view.verticalScrollBar().setValue(self.log_view.verticalScrollBar().maximum())

    def make_tray(self):
        icon_file = icon_path()
        icon = QIcon(str(icon_file if icon_file.is_file() else mark_path()))
        self.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip(PRODUCT_NAME)
        menu = QMenu()
        menu.addAction("显示工作台", self.restore)
        menu.addAction("停止变声", self.stop)
        menu.addSeparator()
        menu.addAction("退出", self.close)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self.restore() if reason == QSystemTrayIcon.DoubleClick else None)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def to_tray(self):
        if self.tray.isVisible():
            self.hide()
            self.tray.showMessage(WORDMARK, "应用已收起，双击托盘图标可恢复。", QSystemTrayIcon.Information, 1800)
        else:
            self.showMinimized()

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        self.stop_preview()
        if getattr(getattr(self, 'personal', None), 'busy', False):
            self.personal.child.finished.connect(self.close)
            event.ignore()
            return
        if getattr(self, 'speaker_focus', None) and not self.speaker_focus.close():
            self.speaker_focus.child.finished.connect(self.close)
            event.ignore()
            return
        if hasattr(self, 'device_scenes') and self.device_scenes.job is not None:
            self.device_scenes.job.finished.connect(self.close)
            event.ignore()
            return
        if self.catalog_job is not None and self.catalog_job.isRunning():
            self.catalog_job.finished.connect(self.close)
            self.catalog_status.setText('等待目录请求结束后关闭…')
            event.ignore()
            return
        if self.endpoint_alias_task is not None:
            self.endpoint_alias_task.finished.connect(self.close)
            event.ignore()
            return
        dialog = getattr(self, 'resource_dialog', None)
        if dialog is not None:
            if dialog.busy:
                dialog.finished.connect(self.close)
                dialog.reject()
                event.ignore()
                return
            dialog.reject()
        if self.route_check is not None:
            self.route_request_id += 1
            self.route_check.requestInterruption()
            self.route_check.finished.connect(self.close)
            event.ignore();return
        if self.model_download and self.model_download.isRunning():
            self.model_download.requestInterruption();self.model_download.finished.connect(self.close)
            self.model_status.setText('正在暂停模型下载后关闭…');event.ignore();return
        if self.account_panel.job and self.account_panel.job.isRunning():
            self.account_panel.job.finished.connect(self.close)
            self.account_panel.status.setText("正在关闭…")
            event.ignore()
            return
        if getattr(self, 'natural_mode', None) and not self.natural_mode.close():
            event.ignore()
            return
        self.hotkeys.close()
        self.bridge.close()
        self.tray.hide()
        event.accept()
