"""Layouts that preserve complete controls as the available width changes."""
from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtWidgets import QGridLayout, QLayout, QSizePolicy, QWidget
from shiboken6 import isValid


class FlowLayout(QLayout):
    """Wrap whole actions, never their labels or their click targets."""

    def __init__(self, parent=None, spacing=8):
        super().__init__(parent)
        self.items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item):
        self.items.append(item)

    def count(self):
        self._prune_deleted()
        return len(self.items)

    def itemAt(self, index):
        self._prune_deleted()
        return self.items[index] if 0 <= index < len(self.items) else None

    def takeAt(self, index):
        self._prune_deleted()
        return self.items.pop(index) if 0 <= index < len(self.items) else None

    def _prune_deleted(self):
        # Qt can destroy QWidgetItems when a widget moves to a different layout.
        # Python references must not be used after that native ownership change.
        self.items[:] = [item for item in self.items if isValid(item)]

    def expandingDirections(self):
        return Qt.Orientations()

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._arrange(QRect(0, 0, width, 0), False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._arrange(rect, True)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        self._prune_deleted()
        size = QSize()
        for item in self.items:
            if not item.isEmpty():
                size = size.expandedTo(item.minimumSize()).expandedTo(item.sizeHint())
        left, top, right, bottom = self.getContentsMargins()
        return size + QSize(left + right, top + bottom)

    def _arrange(self, rect, apply):
        self._prune_deleted()
        left, top, right, bottom = self.getContentsMargins()
        x, y, line_height = rect.x() + left, rect.y() + top, 0
        edge = rect.right() - right + 1
        for item in self.items:
            if item.isEmpty():
                continue
            size = item.sizeHint().expandedTo(item.minimumSize())
            if line_height and x + size.width() > edge:
                x = rect.x() + left
                y += line_height + self.spacing()
                line_height = 0
            if apply:
                item.setGeometry(QRect(x, y, size.width(), size.height()))
            x += size.width() + self.spacing()
            line_height = max(line_height, size.height())
        return y + line_height + bottom - rect.y()


class AdaptiveGrid(QWidget):
    """Reflow existing widgets without recreating their state or signals."""

    def __init__(self, breakpoints, *, spacing=18, stretches=None):
        super().__init__()
        self.breakpoints = breakpoints
        self.stretches = stretches or []
        self.widgets = []
        self.columns = 0
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(spacing)
        self.grid.setSizeConstraint(QLayout.SetNoConstraint)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def minimumSizeHint(self):
        # A previous multi-column arrangement must not prevent shrinking.
        return QSize(0, self.grid.minimumSize().height())

    def set_widgets(self, widgets):
        self.widgets = list(widgets)
        self.columns = 0
        self._reflow()

    def resizeEvent(self, event):
        self._reflow()
        super().resizeEvent(event)

    def _reflow(self):
        scale = max(1.0, self.fontMetrics().height() / 18)
        columns = 1
        for width, count in self.breakpoints:
            if self.width() >= width * scale:
                columns = count
        if columns == self.columns:
            return
        old_columns = self.columns
        self.columns = columns
        while self.grid.count():
            self.grid.takeAt(0)
        for column in range(max(old_columns, columns)):
            self.grid.setColumnStretch(column, 0)
        for index, widget in enumerate(self.widgets):
            self.grid.addWidget(widget, index // columns, index % columns)
        for column in range(columns):
            stretch = self.stretches[column] if columns == len(self.stretches) else 1
            self.grid.setColumnStretch(column, stretch)
        self.updateGeometry()
