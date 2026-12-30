"""Solid native studio surfaces; legacy class names retain controller APIs."""
from PySide6.QtCore import Property, QEasingCurve, QRectF, QSize, Qt, QPropertyAnimation
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QCheckBox, QFrame, QPushButton, QWidget

from .appearance import colors, motion_enabled


class LiquidBackdrop(QWidget):
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(colors(self)['backdrop']))


class GlassPanel(QFrame):
    def __init__(self, kind='card', parent=None):
        super().__init__(parent)
        self.setObjectName(kind)
        self.kind = kind
        self.setAttribute(Qt.WA_TranslucentBackground)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        palette = colors(self)
        rect = QRectF(self.rect()).adjusted(2, 1, -2, -4)
        painter.setBrush(QColor(palette['hero'] if self.kind in ('hero', 'promotion') else palette['surface']))
        painter.setPen(QPen(QColor(palette['line']), 1))
        painter.drawRoundedRect(rect, 12, 12)


class GlassCheckBox(QCheckBox):
    """A real accessible checkbox with an animated indicator on the trailing edge."""
    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self._position = 0.
        self.animation = QPropertyAnimation(self, b'position', self)
        self.animation.setDuration(160)
        self.animation.setEasingCurve(QEasingCurve.OutCubic)
        self.toggled.connect(self._toggle)
        self.setMinimumHeight(30)
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self):
        return QSize(self.fontMetrics().horizontalAdvance(self.text()) + 50,
                     max(30, self.fontMetrics().height() + 8))

    def minimumSizeHint(self):
        return self.sizeHint()

    def _toggle(self, checked):
        self.animation.stop()
        if motion_enabled(self) and self.isVisible():
            self.animation.setStartValue(self._position)
            self.animation.setEndValue(float(checked))
            self.animation.start()
        else:
            self.set_position(float(checked))

    def get_position(self):
        return self._position

    def set_position(self, value):
        self._position = value
        self.update()

    position = Property(float, get_position, set_position)

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        palette = colors(self)
        painter.setOpacity(1 if self.isEnabled() else .48)
        painter.setPen(QColor(palette['ink']))
        painter.drawText(self.rect().adjusted(0, 0, -44, 0), Qt.AlignVCenter | Qt.AlignLeft, self.text())
        track = QRectF(self.width() - 34, (self.height()-19)/2, 32, 19)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(palette['accent'] if self.isChecked() else palette['line']))
        painter.drawRoundedRect(track, 10, 10)
        position = self._position if self.animation.state() == QPropertyAnimation.Running else float(self.isChecked())
        knob = QRectF(track.x()+2+13*position, track.y()+2, 15, 15)
        painter.setBrush(QColor(palette['on_accent'] if self.isChecked() else palette['ink']))
        painter.drawEllipse(knob)
        if self.hasFocus():
            painter.setPen(QPen(QColor(palette['accent']), 1.5))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)


class GlassButton(QPushButton):
    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self._hover = 0.
        self.animation = QPropertyAnimation(self, b'hoverAmount', self)
        self.animation.setDuration(140)

    def hover_amount(self):
        return self._hover

    def set_hover_amount(self, value):
        self._hover = value
        self.update()

    hoverAmount = Property(float, hover_amount, set_hover_amount)

    def animate_hover(self, value):
        if self.objectName() not in ('primary', 'community'):
            return
        self.animation.stop()
        if motion_enabled(self):
            self.animation.setStartValue(self._hover)
            self.animation.setEndValue(value)
            self.animation.start()
        else:
            self.set_hover_amount(value)

    def enterEvent(self, event):
        self.animate_hover(1.)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.animate_hover(0.)
        super().leaveEvent(event)

    def paintEvent(self, event):
        if self.objectName() not in ('primary', 'community'):
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -2)
        palette = colors(self)
        community = self.objectName() == 'community'
        base = QColor(palette['hero'] if community else palette['action'])
        if not self.isEnabled():
            base = QColor(palette['input'])
        elif self.isDown():
            base = base.darker(106)
        else:
            base = base.lighter(100 + int(self._hover * 4))
        painter.setPen(QPen(QColor(palette['line']) if community or not self.isEnabled() else base, 1))
        painter.setBrush(base)
        painter.drawRoundedRect(rect, 9, 9)
        foreground = palette['accent'] if community else palette['on_action']
        painter.setPen(QColor(foreground if self.isEnabled() else palette['disabled']))
        text_rect = rect.translated(0, 1 if self.isDown() else 0)
        painter.drawText(text_rect, Qt.AlignCenter, self.text())
        if self.hasFocus():
            painter.setPen(QPen(QColor(palette['accent'] if community else palette['on_action']), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 8, 8)
