"""Apple Silicon development client using shared catalogue and RVC code."""
import json
from pathlib import Path
from PySide6.QtCore import Qt, QSize, QUrl
from PySide6.QtGui import QIcon, QPixmap, QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QPushButton, QSlider,
    QButtonGroup, QFrame, QInputDialog, QProgressBar, QScrollArea, QStackedWidget, QTextEdit, QVBoxLayout, QWidget)
from .domain import app_root, atomic_json, read_catalog, user_root
from .macos_bridge import MacBridge
from .macos_engine import asset_status, voice_controls
from .macos_audio import is_virtual_microphone, routing_status, VIRTUAL_MIC_UID
from .preview_audio import AudioPreview
from .branding import ENGLISH_WORDMARK, PRODUCT_NAME, SLOGAN, WORDMARK, icon_path, mark_path
from .theme import stylesheet
from .library_preferences import LibraryPreferences
from .responsive_ui import FlowLayout
from .community import SUPPORT_GROUP_NUMBER, SUPPORT_GROUP_URL

MAC_VERSION = '0.3.1-dev'
STYLE = stylesheet('dark') + """
QWidget { font-family:'PingFang SC', 'Microsoft YaHei UI', 'Segoe UI'; }
QLabel#title { font-size:27px; font-weight:700; }
QLabel#section { font-size:16px; font-weight:600; }
QLabel#eyebrow { font-size:11px; letter-spacing:2px; }
QPushButton { padding:9px 14px; }
QPushButton#nav { padding:13px 15px; }
QPushButton#nav:checked { border-left:3px solid #D8F36A; }
QLineEdit, QComboBox, QTextEdit { min-height:22px; }
QListWidget { background:transparent; border:0; }
QListWidget::item { background:#191E1D; border:1px solid #323C37; border-radius:10px; padding:10px; }
QListWidget::item:selected { background:#222B23; border:2px solid #D8F36A; }
QProgressBar { max-height:7px; }
"""


def text(value, kind='', wrap=False):
    widget = QLabel(value)
    widget.setObjectName(kind)
    widget.setWordWrap(wrap)
    return widget


def card(title, kind='card'):
    frame = QFrame()
    frame.setObjectName(kind)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(13)
    if title:
        layout.addWidget(text(title, 'section'))
    return frame, layout


class MacWindow(QMainWindow):
    PAGE_NAMES = ('变声工作台', '音色库', 'OBS 接入', '设备与设置')

    def __init__(self):
        super().__init__()
        self.setWindowTitle(PRODUCT_NAME + ' · Mac ' + MAC_VERSION)
        if icon_path().is_file():
            self.setWindowIcon(QIcon(str(icon_path())))
        self.resize(1220, 850)
        self.setMinimumSize(1024, 700)
        self.setStyleSheet(STYLE)
        self.rows, self.models = [], read_catalog()
        self.library_preferences = LibraryPreferences(user_root())
        self.free_models = [row for row in self.models if row.free]
        self.state_file = user_root() / 'mac-settings.json'
        try:
            self.saved = json.loads(self.state_file.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            self.saved = {}
        if not isinstance(self.saved, dict):
            self.saved = {}
        try:
            self.saved.update(voice_controls(self.saved))
        except ValueError:
            self.saved.update(voice_controls({}))
        if type(self.saved.get('pitch', 0)) is not int:
            self.saved['pitch'] = 0
        self.bridge = MacBridge(self)
        self.bridge.message.connect(self.on_message)
        self.bridge.failed.connect(self.show_error)
        self.preview = AudioPreview(self)
        self.preview.finished.connect(self.preview_finished)
        self.preview.failed.connect(self.show_error)
        root = QWidget()
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        side = QWidget()
        side.setObjectName('sidebar')
        sidebar = QVBoxLayout(side)
        sidebar.setContentsMargins(18, 28, 18, 20)
        sidebar.setSpacing(12)
        brand = QHBoxLayout()
        logo = text('')
        logo.setPixmap(QPixmap(str(mark_path())).scaled(58, 58, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        logo.setFixedSize(58, 58)
        brand.addWidget(logo)
        names = QVBoxLayout()
        names.addWidget(text(WORDMARK, 'title'))
        names.addWidget(text(ENGLISH_WORDMARK, 'eyebrow'))
        brand.addLayout(names)
        sidebar.addLayout(brand)
        sidebar.addWidget(text(SLOGAN, 'muted', True))
        sidebar.addSpacing(30)
        sidebar.addWidget(text('创作空间', 'muted'))
        self.nav = []
        group = QButtonGroup(self)
        group.setExclusive(True)
        for i, title in enumerate(self.PAGE_NAMES):
            button = QPushButton(title)
            button.setObjectName('nav')
            button.setCheckable(True)
            button.toggled.connect(lambda checked, n=i: self.show_page(n) if checked else None)
            group.addButton(button)
            sidebar.addWidget(button)
            self.nav.append(button)
        sidebar.addStretch()
        sidebar.addWidget(text('专属声音空间', 'section'))
        sidebar.addWidget(text('本地变声 · Apple Silicon', 'muted'))
        sidebar.addWidget(text('2 款免费音色可用于变声\n全部音色均可试听', 'muted', True))
        sidebar.addSpacing(10)
        side.setMinimumHeight(side.sizeHint().height())
        self.sidebar_scroll = QScrollArea()
        self.sidebar_scroll.setWidgetResizable(True)
        self.sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sidebar_scroll.setWidget(side)
        pane = QWidget()
        pane.setObjectName('sidebar')
        pane.setFixedWidth(202)
        pane_layout = QVBoxLayout(pane)
        pane_layout.setContentsMargins(0, 0, 0, 0)
        pane_layout.addWidget(self.sidebar_scroll, 1)
        support = QWidget()
        support_layout = QVBoxLayout(support)
        support_layout.setContentsMargins(18, 8, 18, 18)
        self.support_button = QPushButton('导出诊断信息')
        self.support_button.setObjectName('community')
        self.support_button.setMinimumHeight(40)
        self.support_button.setToolTip('社区支持：见项目仓库 Issue')
        self.support_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(SUPPORT_GROUP_URL)))
        support_layout.addWidget(self.support_button)
        support_layout.addWidget(text('社区支持：见项目仓库 Issue', 'muted'))
        support_layout.addWidget(text(MAC_VERSION, 'eyebrow'))
        pane_layout.addWidget(support)
        outer.addWidget(pane)
        main = QVBoxLayout()
        main.setContentsMargins(26, 24, 26, 18)
        main.setSpacing(16)
        header = QHBoxLayout()
        header.addWidget(text(SLOGAN, 'eyebrow'))
        header.addStretch()
        self.badge = text('准备就绪后开始', 'badge')
        header.addWidget(self.badge)
        self.start = QPushButton('开始变声')
        self.start.setObjectName('primary')
        self.stop = QPushButton('停止变声')
        self.start.clicked.connect(self.begin)
        self.stop.clicked.connect(self.bridge.stop)
        header.addWidget(self.start)
        header.addWidget(self.stop)
        main.addLayout(header)
        self.pages = QStackedWidget()
        main.addWidget(self.pages, 1)
        self.build_workbench()
        self.build_library()
        self.build_connection()
        self.build_resources()
        self.status = text('选择音色，连接麦克风，让下一次交流更有个性。', 'muted', True)
        main.addWidget(self.status)
        outer.addLayout(main, 1)
        self.setCentralWidget(root)
        self.show_page(0)
        self.update_voice()
        self.update_readiness()

    def add_page(self, page):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(page)
        self.pages.addWidget(scroll)

    def show_page(self, index):
        self.pages.setCurrentIndex(index)
        self.nav[index].setChecked(True)

    def build_workbench(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 6, 0)
        layout.setSpacing(18)
        layout.addWidget(text('把声音，变成你的风格。', 'title'))
        layout.addWidget(text('选择一个音色，调好声音，再发送到 OBS 或耳机。', 'muted'))
        columns = QHBoxLayout()
        columns.setSpacing(18)
        left, right = QVBoxLayout(), QVBoxLayout()
        left.setSpacing(18)
        right.setSpacing(18)
        hero, h = card('', 'hero')
        h.addWidget(text('当前音色 / CURRENT VOICE', 'eyebrow'))
        row = QHBoxLayout()
        self.hero_art = QLabel()
        self.hero_art.setFixedSize(110, 110)
        row.addWidget(self.hero_art)
        detail = QVBoxLayout()
        self.hero_name = text('', 'section')
        self.hero_description = text('', 'muted', True)
        detail.addWidget(text('已解锁', 'eyebrow'))
        detail.addWidget(self.hero_name)
        detail.addWidget(self.hero_description)
        switch = QPushButton('切换音色  →')
        switch.clicked.connect(lambda: self.show_page(1))
        detail.addWidget(switch)
        row.addLayout(detail, 1)
        h.addLayout(row)
        self.model = QComboBox()
        for model in self.free_models:
            self.model.addItem(model.name, model.id)
        self.model.setCurrentIndex(max(0, self.model.findData(self.saved.get('model_id'))))
        h.addWidget(self.model)
        left.addWidget(hero)
        tuning, tune = card('声音控制')
        self.pitch, self.pitch_label = self.slider(tune, '音调', -24, 24, self.saved.get('pitch', 0), ' 半音')
        self.formant, _ = self.slider(tune, '音色厚度', -60, 60, self.saved.get('formant', 0) * 10, '', 10)
        self.denoise_strength, _ = self.slider(tune, '降噪强度', 0, 100, self.saved.get('denoise_strength', .5) * 100, '%')
        self.input_noise = QCheckBox('麦克风降噪')
        self.input_noise.setChecked(self.saved.get('input_denoise', True))
        tune.addWidget(self.input_noise)
        self.quality_guard = QCheckBox('接缝稳定与输出过载保护')
        self.quality_guard.setChecked(self.saved.get('quality_guard', True))
        tune.addWidget(self.quality_guard)
        self.pitch_protection = QComboBox()
        self.pitch_protection.setAccessibleName('音高保护')
        for title, value in [('音高保护 · 关闭／唱歌', 'off'), ('音高保护 · 自然讲话', 'natural'), ('音高保护 · 较强限制', 'strong')]:
            self.pitch_protection.addItem(title, value)
        self.pitch_protection.setCurrentIndex(max(0, self.pitch_protection.findData(self.saved.get('pitch_protection', 'off'))))
        self.pitch_protection.setToolTip('平滑限制过高的合成音高，保留清音与正常语调；高音和唱歌建议关闭。')
        tune.addWidget(self.pitch_protection)
        self.tail_protection = QCheckBox('保护轻声与尾音')
        self.tail_protection.setChecked(self.saved.get('tail_protection', True) is True)
        tune.addWidget(self.tail_protection)
        tune.addWidget(text('50% 为完整 RNNoise；更高强度进一步抑制残余底噪，也可能影响轻声。', 'muted', True))
        reset = QPushButton('恢复自然人声设置')
        reset.clicked.connect(self.reset_tuning)
        tune.addWidget(reset)
        left.addWidget(tuning)
        route, routing = card('音频连接')
        self.route_mode = QComboBox()
        self.route_mode.addItem('发送到 OBS／游戏 · 虚拟麦克风', 'virtual')
        self.route_mode.addItem('本机耳机试听', 'preview')
        self.route_mode.setCurrentIndex(max(0, self.route_mode.findData(self.saved.get('route_mode', 'virtual'))))
        self.microphone, self.output = QComboBox(), QComboBox()
        self.microphone.addItem('请刷新并选择实体麦克风', '')
        self.output.addItem('请刷新并选择输出设备', '')
        for name, combo in [('使用方式', self.route_mode), ('① 原声麦克风', self.microphone), ('② 变声输出', self.output)]:
            routing.addWidget(text(name, 'muted'))
            combo.setAccessibleName(name)
            routing.addWidget(combo)
        self.refresh = QPushButton('刷新音频设备')
        self.refresh.clicked.connect(self.probe)
        routing.addWidget(self.refresh)
        self.headphones = QCheckBox('我使用耳机进行本机试听')
        routing.addWidget(self.headphones)
        self.route_hint = text('', 'muted', True)
        routing.addWidget(self.route_hint)
        right.addWidget(route)
        processing, proc = card('处理设置')
        self.backend = QComboBox()
        self.backend.addItem('CPU · 稳定兼容', 'cpu')
        self.backend.addItem('Apple GPU · MPS', 'mps')
        self.backend.setCurrentIndex(max(0, self.backend.findData(self.saved.get('backend', 'cpu'))))
        self.buffer = QComboBox()
        for value, title in ((160, '响应优先 · 160 ms'), (240, '均衡推荐 · 240 ms'), (320, '稳定优先 · 320 ms')):
            self.buffer.addItem(title, value)
        self.buffer.setCurrentIndex(max(0, self.buffer.findData(self.saved.get('block_ms', 240))))
        proc.addWidget(self.backend)
        proc.addWidget(self.buffer)
        proc.addWidget(text('播放增加 80–120 ms 余量以吸收处理波动；处理块和余量都不是完整讲话延迟。', 'muted', True))
        right.addWidget(processing)
        right.addStretch()
        columns.addLayout(left, 3)
        columns.addLayout(right, 2)
        layout.addLayout(columns)
        activity, a = card('声音活动')
        meters = QHBoxLayout()
        self.input_meter, self.output_meter = QProgressBar(), QProgressBar()
        for name, meter in [('原声输入', self.input_meter), ('变声输出', self.output_meter)]:
            stack = QVBoxLayout()
            stack.addWidget(text(name, 'muted'))
            meter.setRange(0, 100)
            meter.setValue(0)
            meter.setTextVisible(False)
            stack.addWidget(meter)
            meters.addLayout(stack)
        a.addLayout(meters)
        self.metrics = text('开始变声后显示真实电平与处理状态', 'muted', True)
        a.addWidget(self.metrics)
        layout.addWidget(activity)
        self.add_page(page)
        self.model.currentIndexChanged.connect(self.update_voice)
        for combo in (self.model, self.microphone, self.output, self.backend, self.buffer):
            combo.currentIndexChanged.connect(self.update_readiness)
        self.headphones.toggled.connect(self.update_readiness)
        self.route_mode.currentIndexChanged.connect(self.populate_devices)

    def slider(self, layout, name, minimum, maximum, value, unit, factor=1):
        row = QHBoxLayout()
        row.addWidget(text(name))
        row.addStretch()
        label = text('', 'muted')
        row.addWidget(label)
        layout.addLayout(row)
        slider = QSlider(Qt.Horizontal)
        slider.setAccessibleName(name)
        slider.setRange(minimum, maximum)
        slider.setValue(round(value) if isinstance(value, (int, float)) else 0)
        def changed(v):
            label.setText(f'{v / factor:g}{unit}')
        slider.valueChanged.connect(changed)
        changed(slider.value())
        layout.addWidget(slider)
        return slider, label

    def update_voice(self, *_):
        if not hasattr(self, 'model'):
            return
        model = self.selected_model()
        self.hero_name.setText(model.name)
        self.hero_description.setText(model.subtitle or model.description)
        pixmap = QPixmap(str(app_root() / 'data/avatars' / model.avatar)) if model.avatar else QPixmap()
        self.hero_art.setPixmap(pixmap.scaled(110, 110, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self.hero_art.setAccessibleName(model.name + ' 音色头像')
        self.update_readiness()

    def reset_tuning(self):
        if self.bridge.state != 'idle':
            return
        self.pitch.setValue(0)
        self.formant.setValue(0)
        self.denoise_strength.setValue(50)
        self.input_noise.setChecked(True)
        self.quality_guard.setChecked(True)
        self.pitch_protection.setCurrentIndex(0)
        self.tail_protection.setChecked(True)

    def build_connection(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.connection_status = QLabel('刷新设备以检查虚拟麦克风。')
        self.connection_status.setWordWrap(True)
        layout.addWidget(self.connection_status)
        self.install_driver = QPushButton('打开虚拟麦克风安装包')
        self.install_driver.clicked.connect(self.open_driver_installer)
        layout.addWidget(self.install_driver)
        instructions = QLabel(
            '1. 安装“声域虚拟麦克风”驱动，保存工作后手动重启 Mac。\n\n'
            '2. 在“实时变声”选择实体麦克风，使用方式选“发送到 OBS／游戏”，'
            '变声输出选“声域虚拟麦克风”，然后开始变声。\n\n'
            '3. OBS：来源 → ＋ → 音频输入采集 → 设备选“声域虚拟麦克风”。'
            '录音权限需允许 OBS；避免再添加同一设备的全局麦克风，造成双重收音。\n\n'
            '4. 游戏：语音设置 → 输入设备选“声域虚拟麦克风”，输出设备保留耳机。'
            '若游戏只读取系统默认输入，请手动将 macOS 默认输入改为该虚拟麦克风，'
            '退出测试后恢复实体麦克风。\n\n'
            '耳机监听：可在 OBS 高级音频属性中启用监听，监听设备选实体耳机；'
            '不要监听回虚拟麦克风。停止变声后虚拟麦克风应为静音。')
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        refresh = QPushButton('检查虚拟麦克风')
        refresh.clicked.connect(self.probe)
        layout.addWidget(refresh)
        guide = QPushButton('打开安装与接入说明')
        guide.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(app_root() / 'docs/Mac虚拟麦克风接入指南.md'))))
        layout.addWidget(guide)
        layout.addStretch()
        self.add_page(page)

    def open_driver_installer(self):
        name = 'VoxModAudio-0.2.0-arm64-dev.pkg'
        candidates = [app_root() / 'drivers' / name, app_root() / 'dist/macos-driver' / name]
        package = next((path for path in candidates if path.is_file()), None)
        if package is None:
            self.show_error('未找到驱动安装包，请从本次 Mac 开发版交付目录打开。')
        elif self.bridge.state != 'idle':
            self.show_error('请先停止变声，再安装虚拟麦克风。')
        elif QDesktopServices.openUrl(QUrl.fromLocalFile(str(package))):
            self.status.setText('已打开驱动安装包。安装需管理员验证；完成后保存工作并手动重启 Mac。')
        else:
            self.show_error('无法打开安装包，请从交付目录手动打开。')

    def populate_devices(self, *_):
        for combo, direction, saved_key in ((self.microphone, 'input', 'input_key'), (self.output, 'output', 'output_key')):
            previous = combo.currentData() or self.saved.get(saved_key, '')
            combo.blockSignals(True)
            combo.clear()
            combo.addItem('请选择设备', '')
            for row in self.rows:
                allowed = (not row['virtual'] and row['max_input_channels'] > 0) if direction == 'input' else (
                    is_virtual_microphone(row) if self.route_mode.currentData() == 'virtual' else
                    not row['virtual'] and row['max_output_channels'] > 0)
                if allowed:
                    combo.addItem(row['name'], row['key'])
            index = combo.findData(previous)
            if index >= 0:
                combo.setCurrentIndex(index)
            elif previous:
                combo.setItemText(0, '先前设备不可用，请重新选择')
            combo.blockSignals(False)
        self.update_readiness()

    def build_library(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(text('找到你的下一种声音。', 'title'))
        layout.addWidget(text('选择音色先试听；免费音色可以直接应用到工作台。', 'muted'))
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索音色、声音风格或我的备注')
        self.search.textChanged.connect(self.filter_library)
        layout.addWidget(self.search)
        self.library_filter = QComboBox()
        for title, value in (('全部音色', 'all'), ('免费变声', 'free'), ('男声', 'male'), ('女声', 'female')):
            self.library_filter.addItem(title, value)
        self.library_filter.currentIndexChanged.connect(lambda: self.filter_library(self.search.text()))
        layout.addWidget(self.library_filter)
        self.library_collection = QComboBox()
        for title, value in [('全部音色', 'all'), ('已下载', 'downloaded'), ('收藏夹', 'favorites')]:
            self.library_collection.addItem(title, value)
        self.library_collection.currentIndexChanged.connect(lambda: self.filter_library(self.search.text()))
        layout.addWidget(self.library_collection)
        self.library = QListWidget()
        self.library.setViewMode(QListWidget.IconMode)
        self.library.setResizeMode(QListWidget.Adjust)
        self.library.setMovement(QListWidget.Static)
        self.library.setSpacing(10)
        self.library.setIconSize(QSize(112, 112))
        self.library.setWordWrap(True)
        for model in self.models:
            item = QListWidgetItem(model.name + ('\n免费变声' if model.free else '\n音色试听'))
            item.setSizeHint(QSize(172, 188))
            item.setData(Qt.UserRole, model.id)
            item.setToolTip(' / '.join(model.aliases))
            if model.avatar:
                item.setIcon(QIcon(str(app_root() / 'data/avatars' / model.avatar)))
            self.library.addItem(item)
        self.library.setCurrentRow(0)
        self.library.currentRowChanged.connect(self.update_library_action)
        layout.addWidget(self.library, 1)
        row = FlowLayout()
        play, stop = QPushButton('试听所选音色'), QPushButton('停止试听')
        play.clicked.connect(self.play_preview)
        stop.clicked.connect(self.stop_preview)
        row.addWidget(play)
        row.addWidget(stop)
        self.apply_voice = QPushButton('应用此音色')
        self.apply_voice.setObjectName('primary')
        self.apply_voice.clicked.connect(self.apply_library_voice)
        row.addWidget(self.apply_voice)
        self.favorite_voice = QPushButton('☆ 收藏')
        self.favorite_voice.setObjectName('favorite')
        self.favorite_voice.setCheckable(True)
        self.favorite_voice.clicked.connect(self.toggle_library_favorite)
        row.addWidget(self.favorite_voice)
        self.note_voice = QPushButton('添加备注')
        self.note_voice.clicked.connect(self.edit_library_note)
        row.addWidget(self.note_voice)
        layout.addLayout(row)
        self.voice_note = text('', 'muted', True)
        self.voice_note.setTextFormat(Qt.PlainText)
        layout.addWidget(self.voice_note)
        layout.addWidget(QLabel('标准试听仅展示音色示例，实际效果随输入声音与调音变化。'))
        self.add_page(page)
        self.update_library_action()

    def update_library_action(self, *_):
        if not hasattr(self, 'apply_voice'):
            return
        item = self.library.currentItem()
        self.apply_voice.setEnabled(bool(item and item.data(Qt.UserRole) in {m.id for m in self.free_models}
                                        and self.bridge.state == 'idle' and not item.isHidden()))
        if hasattr(self, 'favorite_voice'):
            available = bool(item and not item.isHidden())
            identity = item.data(Qt.UserRole) if available else ''
            favorite = self.library_preferences.favorite(identity)
            self.favorite_voice.setEnabled(available)
            self.favorite_voice.setChecked(favorite)
            self.favorite_voice.setText('★ 已收藏' if favorite else '☆ 收藏')
            self.note_voice.setEnabled(available)
            note = self.library_preferences.note(identity)
            self.note_voice.setText('编辑备注' if note else '添加备注')
            self.voice_note.setText('我的备注：' + note if note else '')

    def toggle_library_favorite(self):
        item = self.library.currentItem()
        if item is None or item.isHidden():
            return
        identity = item.data(Qt.UserRole)
        try:
            self.library_preferences.update(identity, favorite=not self.library_preferences.favorite(identity))
        except OSError:
            self.show_error('收藏未保存，请检查本机用户数据目录是否可写。')
        self.filter_library(self.search.text())

    def edit_library_note(self):
        item = self.library.currentItem()
        if item is None or item.isHidden():
            return
        identity = item.data(Qt.UserRole)
        dialog = QInputDialog(self)
        dialog.setWindowTitle('音色私人备注')
        dialog.setLabelText('仅保存在本机，可用于搜索；最多 160 字。')
        dialog.setTextValue(self.library_preferences.note(identity))
        dialog.findChild(QLineEdit).setMaxLength(LibraryPreferences.MAX_NOTE)
        if dialog.exec() == QInputDialog.Accepted:
            try:
                self.library_preferences.update(identity, note=dialog.textValue())
            except (OSError, ValueError):
                self.show_error('备注未保存，请检查本机用户数据目录是否可写。')
            self.filter_library(self.search.text())

    def apply_library_voice(self):
        if not self.apply_voice.isEnabled():
            return
        self.model.setCurrentIndex(self.model.findData(self.library.currentItem().data(Qt.UserRole)))
        self.show_page(0)

    def build_resources(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel('基础资源目录应包含 hubert_base 和 rmvpe 两个子目录。'))
        row = QHBoxLayout()
        self.assets = QLineEdit(str(self.saved.get('assets', '')))
        self.assets.setPlaceholderText('选择原项目的 assets 目录')
        browse = QPushButton('选择目录')
        browse.clicked.connect(self.choose_assets)
        row.addWidget(self.assets, 1)
        row.addWidget(browse)
        layout.addLayout(row)
        self.resource_report = QTextEdit()
        self.resource_report.setReadOnly(True)
        layout.addWidget(self.resource_report, 1)
        self.diagnostic = QTextEdit()
        self.diagnostic.setReadOnly(True)
        self.diagnostic.setMaximumHeight(170)
        layout.addWidget(self.diagnostic)
        export = QPushButton('导出当前诊断')
        export.clicked.connect(self.export_diagnostic)
        layout.addWidget(export)
        self.assets.textChanged.connect(self.update_readiness)
        self.add_page(page)

    def selected_model(self):
        return next(row for row in self.models if row.id == self.model.currentData())

    def update_readiness(self, *_):
        if not hasattr(self, 'assets'):
            return
        report = asset_status(self.assets.text().strip(), self.selected_model())
        self.resource_report.setPlainText('仍需准备：\n' + '\n'.join('• ' + value for value in report['missing']) if report['missing'] else
            '资源路径与模型大小检查通过。开始前仍会校验模型完整 SHA256；实际推理和收音需单独验收。')
        active = self.bridge.state != 'idle'
        selected = next((row for row in self.rows if row['key'] == self.output.currentData()), None)
        virtual = self.route_mode.currentData() == 'virtual'
        route_ready = bool(selected and (is_virtual_microphone(selected) if virtual else
                           not selected['virtual'] and self.headphones.isChecked()))
        self.start.setEnabled(report['ready'] and bool(self.microphone.currentData()) and route_ready and not active)
        self.stop.setEnabled(active)
        for widget in (self.refresh, self.model, self.backend, self.microphone, self.output, self.pitch,
                       self.formant, self.denoise_strength, self.input_noise, self.quality_guard,
                       self.buffer, self.headphones, self.assets, self.route_mode, self.pitch_protection, self.tail_protection):
            widget.setEnabled(not active)
        self.update_library_action()
        self.headphones.setVisible(not virtual)
        self.route_hint.setText(('请在 OBS／游戏的输入设备选择“' + selected['name'] + '”。') if virtual and selected else
            '尚未选择可用于 OBS／游戏的虚拟麦克风，请查看“OBS 接入”页。' if virtual else
            '请佩戴耳机；此模式在本机播放变声结果。')
        if hasattr(self, 'connection_status'):
            self.install_driver.setEnabled(not active)
            routing = routing_status(self.rows)
            self.connection_status.setText(('声域虚拟麦克风已就绪。' if routing['driver_ready'] else '尚未检测到声域虚拟麦克风。') +
                f' 实体麦克风 {routing["physical_microphones"]} 个，可用虚拟麦克风 {len(routing["virtual_microphones"])} 个。')

    def probe(self):
        try:
            self.bridge.request('probe')
            self.status.setText('正在读取 Core Audio 设备和推理能力…')
            self.update_readiness()
        except Exception as error:
            self.show_error(str(error))

    def on_message(self, body):
        if body['event'] == 'probe':
            self.rows = body['devices']
            self.populate_devices()
            self.status.setText(f'已识别 {len(self.rows)} 个 Core Audio 设备。MPS：' + ('可用，完整模型仍需验证' if body['mps'] else '不可用，可使用 CPU'))
        elif body['event'] == 'state':
            labels = dict(idle='已停止', loading='正在加载并校验模型…', running='正在变声 · 音频在本机处理')
            self.badge.setText(labels.get(body['state'], body['state']))
            if body['state'] == 'idle':
                self.input_meter.setValue(0)
                self.output_meter.setValue(0)
        elif body['event'] == 'progress':
            self.status.setText(body['message'])
        elif body['event'] == 'metrics':
            p95 = body.get('rolling_timings', {}).get('p95_ms')
            p95_text = f'{p95:.1f}' if p95 is not None else '—'
            self.metrics.setText(f'处理 {body["inference_ms"]} ms  ·  P95 {p95_text} ms  ·  播放余量 {body.get("playback_reserve_ms", 0):g} ms\n输出欠载（含启动）{body["output_underruns"]}  ·  丢块 {body["input_dropped"] + body.get("output_dropped", 0)}')
            self.input_meter.setValue(round(min(1., max(0., body.get('input_level', 0))) * 100))
            self.output_meter.setValue(round(min(1., max(0., body.get('output_level', 0))) * 100))
        self.diagnostic.append(json.dumps(body, ensure_ascii=False))
        self.update_readiness()

    def begin(self):
        if not self.start.isEnabled():
            return
        self.preview.stop()
        try:
            self.bridge.request('start', config=dict(model_id=self.model.currentData(), assets=self.assets.text().strip(),
                backend=self.backend.currentData(), pitch=self.pitch.value(), block_ms=self.buffer.currentData(),
                formant=self.formant.value() / 10, denoise_strength=self.denoise_strength.value() / 100,
                input_denoise=self.input_noise.isChecked(), quality_guard=self.quality_guard.isChecked(),
                pitch_protection=self.pitch_protection.currentData(), tail_protection=self.tail_protection.isChecked(),
                input_key=self.microphone.currentData(), output_key=self.output.currentData(),
                route_mode=self.route_mode.currentData(), headphones_confirmed=self.headphones.isChecked()))
            self.update_readiness()
        except Exception as error:
            self.show_error(str(error))

    def show_error(self, message):
        self.status.setText(message)
        self.diagnostic.append(message)
        self.update_readiness()

    def choose_assets(self):
        directory = QFileDialog.getExistingDirectory(self, '选择基础模型 assets 目录')
        if directory:
            self.assets.setText(directory)

    def filter_library(self, text):
        needle = text.casefold().strip()
        by_id = {row.id: row for row in self.models}
        for index in range(self.library.count()):
            item = self.library.item(index)
            model = by_id[item.data(Qt.UserRole)]
            category = self.library_filter.currentData()
            match = (category == 'all' or category == 'free' and model.free or model.gender == category)
            collection = self.library_collection.currentData()
            collected = (collection == 'all' or collection == 'downloaded' and model.installed
                         or collection == 'favorites' and self.library_preferences.favorite(model.id))
            item.setHidden(not match or not collected or needle not in ' '.join(
                (model.name, model.subtitle, *model.aliases, self.library_preferences.note(model.id))).casefold())
        self.update_library_action()

    def play_preview(self):
        if self.bridge.state in ('loading', 'running', 'stopping'):
            self.show_error('请先停止变声，再试听音色')
            return
        item = self.library.currentItem()
        if item is None:
            return
        model = next(row for row in self.models if row.id == item.data(Qt.UserRole))
        try:
            if not model.preview:
                raise FileNotFoundError('此音色的试听资源未准备')
            self.preview.play(app_root() / 'data/previews' / model.preview)
            self.status.setText('正在试听：' + model.name)
        except Exception as error:
            self.show_error(str(error))

    def stop_preview(self):
        self.preview.stop()
        self.status.setText('试听已停止')

    def preview_finished(self):
        if self.status.text().startswith('正在试听：'):
            self.status.setText('试听已结束')

    def export_diagnostic(self):
        path, _ = QFileDialog.getSaveFileName(self, '保存诊断', 'voxmod-mac-diagnostic.json', 'JSON (*.json)')
        if path:
            atomic_json(Path(path), dict(version=MAC_VERSION, resource_status=asset_status(self.assets.text(), self.selected_model()),
                       log=self.diagnostic.toPlainText(), routing=routing_status(self.rows),
                       microphone_opened=self.bridge.state == 'running'))

    def closeEvent(self, event):
        self.preview.stop()
        self.bridge.close()
        atomic_json(self.state_file, dict(model_id=self.model.currentData(), assets=self.assets.text().strip(),
            backend=self.backend.currentData(), input_key=self.microphone.currentData(), output_key=self.output.currentData(),
            pitch=self.pitch.value(), formant=self.formant.value() / 10, block_ms=self.buffer.currentData(),
            denoise_strength=self.denoise_strength.value() / 100, input_denoise=self.input_noise.isChecked(),
            quality_guard=self.quality_guard.isChecked(),
            pitch_protection=self.pitch_protection.currentData(), tail_protection=self.tail_protection.isChecked(),
            route_mode=self.route_mode.currentData()))
        event.accept()
