"""Opt-in built-in rack controls for the independent compatibility test build."""
from dataclasses import asdict, replace

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget
from PySide6.QtCore import Qt

from .noise_rack import NoiseRackConfig, load_config, save_config
from .liquid_widgets import GlassCheckBox as QCheckBox


class NoiseRackPanel(QWidget):
    changed = Signal(dict)
    calibrate = Signal()

    def __init__(self, root, input_key, parent=None):
        super().__init__(parent)
        self.root, self.input_key = root, input_key
        self.config = load_config(root, input_key)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.enabled = QCheckBox('环境降噪增强 · 内置机架')
        self.enabled.setChecked(self.config.enabled)
        self.enabled.setToolTip('可选择 AI 环境降噪、16 频带或停顿抑制。取消勾选恢复原 RNNoise；CABLE 线路保持。')
        layout.addWidget(self.enabled)
        self.algorithm = QComboBox()
        self.algorithm.addItem('停顿抑制 · 保留原声', 'soft_gate')
        self.algorithm.addItem('声核 16 频带 · 需测量底噪', 'jing')
        self.algorithm.addItem('AI 环境降噪 · GTCRN', 'gtcrn')
        self.algorithm.setToolTip('请先停止变声再切换处理方案；实验方案需单独听音对照。')
        self.algorithm.setCurrentIndex(max(0, self.algorithm.findData(self.config.mode)))
        layout.addWidget(self.algorithm)
        self.threshold_row = QWidget()
        row = QHBoxLayout(self.threshold_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel('环境门限'))
        self.threshold = QSlider(Qt.Horizontal)
        self.threshold.setRange(-60, -30)
        self.threshold.setValue(round(self.config.threshold_db))
        self.threshold.setToolTip('向右抑制更多底噪；轻声或尾音变短时向左调。不会自动提高麦克风增益。')
        row.addWidget(self.threshold, 1)
        self.value = QLabel()
        row.addWidget(self.value)
        layout.addWidget(self.threshold_row)
        self.strength_row = QWidget()
        strength_row = QHBoxLayout(self.strength_row)
        strength_row.setContentsMargins(0, 0, 0, 0)
        self.strength_label = QLabel('频带抑制')
        strength_row.addWidget(self.strength_label)
        self.strength = QSlider(Qt.Horizontal)
        self.strength.setRange(0, 100)
        self.strength.setValue(round(self.config.strength))
        self.strength.setToolTip('先测量底噪，建议从 25% 开始；越高抑制越强，也越可能影响轻声和尾音。')
        strength_row.addWidget(self.strength, 1)
        self.strength_value = QLabel()
        strength_row.addWidget(self.strength_value)
        layout.addWidget(self.strength_row)
        self.output_guard = QCheckBox('抑制模型静音底噪')
        self.output_guard.setChecked(self.config.output_guard)
        self.output_guard.setToolTip('平滑压低持续低于 −60 dB 的模型输出，保留 500 ms 尾音保持；影响轻声时可单独关闭。')
        layout.addWidget(self.output_guard)
        self.measure = QPushButton('测量底噪')
        self.measure.clicked.connect(self.calibrate.emit)
        layout.addWidget(self.measure)
        self.hint = QLabel('16 频带已更新，旧底噪需重新测量；该方案固定增加 10 ms。开始后测量并安静约 4 秒。')
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.runtime_status = QLabel('处理状态：未运行')
        self.runtime_status.setWordWrap(True)
        layout.addWidget(self.runtime_status)
        self.enabled.toggled.connect(self._changed)
        self.threshold.valueChanged.connect(self._changed)
        self.strength.valueChanged.connect(self._changed)
        self.algorithm.currentIndexChanged.connect(self._changed)
        self.output_guard.toggled.connect(self._changed)
        self.set_state(False, True)

    def payload(self):
        return asdict(self.config)

    def _changed(self, *args):
        mode = self.algorithm.currentData()
        # A profile was measured after the existing RNNoise settings. Changing
        # algorithms requires an explicit new measurement, rather than guessing.
        profile = self.config.noise_profile if mode == self.config.mode else None
        if mode != self.config.mode and mode == 'gtcrn':
            blocked = self.strength.blockSignals(True)
            self.strength.setValue(85)
            self.strength.blockSignals(blocked)
        self.config = NoiseRackConfig(self.enabled.isChecked(), float(self.threshold.value()),
            mode, float(self.strength.value()), profile, self.output_guard.isChecked())
        save_config(self.root, self.input_key, self.config)
        self.value.setText(f'{self.config.threshold_db:g} dB')
        self.set_state(self._running, self._input_denoise, self._busy)
        self.changed.emit(self.payload())

    def select_input(self, key):
        if key == self.input_key:
            return
        self.input_key = key
        self.config = load_config(self.root, key)
        for control in (self.enabled, self.threshold, self.algorithm, self.strength, self.output_guard):
            control.blockSignals(True)
        self.enabled.setChecked(self.config.enabled)
        self.threshold.setValue(round(self.config.threshold_db))
        self.algorithm.setCurrentIndex(max(0, self.algorithm.findData(self.config.mode)))
        self.strength.setValue(round(self.config.strength))
        self.output_guard.setChecked(self.config.output_guard)
        for control in (self.enabled, self.threshold, self.algorithm, self.strength, self.output_guard):
            control.blockSignals(False)
        self.value.setText(f'{self.config.threshold_db:g} dB')
        self.hint.setText('此麦克风尚未记录底噪，请开始变声后测量。' if self.config.noise_profile is None else '已恢复此麦克风的底噪参数。')
        self.set_state(self._running, self._input_denoise, self._busy)

    def set_state(self, running, input_denoise, busy=False):
        self._running, self._input_denoise, self._busy = running, input_denoise, busy
        self.setEnabled(not busy)
        self.algorithm.setEnabled(not running)
        jing = self.config.mode == 'jing'
        neural = self.config.mode == 'gtcrn'
        pending_profile = self.config.enabled and input_denoise and jing and self.config.noise_profile is None
        self.enabled.setText('环境降噪增强 · 待测量底噪' if pending_profile else '环境降噪增强 · 内置机架')
        self.threshold_row.setVisible(not (jing or neural))
        self.strength_row.setVisible(jing or neural)
        self.strength_label.setText('AI 降噪强度' if neural else '频带抑制')
        self.strength.setToolTip('建议 85%；越高抑制越强，轻声不自然时调低。无需测量底噪。' if neural else
            '先测量底噪，建议从 25% 开始；轻声或尾音受影响时调低。')
        self.threshold.setEnabled(self.config.enabled and input_denoise)
        self.strength.setEnabled(self.config.enabled and input_denoise and not pending_profile)
        self.output_guard.setEnabled(self.config.enabled and input_denoise)
        self.measure.setVisible(not neural)
        self.measure.setEnabled(running and self.config.enabled and input_denoise and not busy and not neural)
        self.measure.setText('测量底噪 · 启用 16 频带' if pending_profile else '测量底噪')
        self._status_style(self.measure, 'primary' if pending_profile else '')
        self._status_style(self.hint, 'warning' if pending_profile else '')
        self.value.setText(f'{self.config.threshold_db:g} dB')
        self.strength_value.setText(f'{self.config.strength:g}%')
        if not self.config.enabled:
            self.hint.setText('增强已关闭，沿用原麦克风降噪。')
        elif not input_denoise:
            self.hint.setText('增强未生效：请开启上方“麦克风降噪”。')
        elif neural:
            self.hint.setText('AI 直接抑制讲话期间的环境噪声，无需测量。此降噪阶段 34 ms，比原方案增加 14 ms；背景讲话仍可能保留。')
        elif jing:
            self.hint.setText('频带抑制已就绪，固定增加 10 ms。' if self.config.noise_profile else
                '频带抑制尚未生效：请开始变声后点击“测量底噪”，安静约 4 秒。当前仅低切和 RNNoise 生效。')
        else:
            self.hint.setText('此方案主要压低不讲话时的噪声；讲话期间的音乐、电视音效可对比 AI 环境降噪。')
        if not running:
            self.runtime_status.setText('处理状态：未运行')

    @staticmethod
    def _status_style(widget, name):
        if widget.objectName() != name:
            widget.setObjectName(name)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()

    def update_runtime(self, snapshot):
        if not self._running:
            self.runtime_status.setText('处理状态：未运行')
        elif not self.config.enabled or not self._input_denoise:
            self.runtime_status.setText('处理状态：增强未启用')
        elif snapshot:
            processor = snapshot.get('active_processor', self.config.mode)
            if processor == 'RNNoise; profile missing':
                processor = '基础 RNNoise · 16 频带未生效，请测量底噪'
            reduction = snapshot.get('attenuation_db')
            extra = f' · 当前能量衰减 {reduction:g} dB（包含人声，不是降噪质量分）' if isinstance(reduction, (int, float)) else ''
            self.runtime_status.setText('处理状态：' + processor + extra)

    def calibration(self, result):
        if result.get('ok'):
            self.config = NoiseRackConfig.parse(dict(self.payload(), **
                ({'noise_profile': result['noise_profile']} if 'noise_profile' in result else {'threshold_db': result['threshold_db']})))
            self.threshold.blockSignals(True)
            self.threshold.setValue(round(self.config.threshold_db))
            self.threshold.blockSignals(False)
            self.value.setText(f'{self.config.threshold_db:g} dB')
            save_config(self.root, self.input_key, self.config)
        self.set_state(self._running, self._input_denoise, self._busy)
        self.hint.setText(result['message'])

    def invalidate(self, message):
        self.config = replace(self.config, noise_profile=None)
        save_config(self.root, self.input_key, self.config)
        self.set_state(self._running, self._input_denoise, self._busy)
        self.hint.setText(message)
