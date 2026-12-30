"""开源版：不弹协议、不采集同意状态。

原来的协议与隐私弹窗已整体移除，仅保留一个可选的本地说明对话框。
"""
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QTextBrowser, QVBoxLayout

from .product_info import POLICY_VERSION, SAFETY_SUMMARY, SAFETY_DETAILS, PRIVACY_DETAILS
from .theme import STYLE

TITLE = '关于本软件'


def consent_current(root=None):
    """开源版没有协议门槛，永远视为已就绪。"""
    return True


def ensure_usage_consent(parent=None):
    """开源版启动不拦截，直接返回 True。"""
    return True


class UsagePrivacyDialog(QDialog):
    """本地说明，无勾选、无需同意，仅告知数据都留在本机。"""

    def __init__(self, parent=None, *, require_consent=False):
        super().__init__(parent)
        self.require_consent = False
        self.setWindowTitle(TITLE)
        self.setStyleSheet(STYLE)
        screen = QApplication.primaryScreen()
        bounds = screen.availableGeometry() if screen else None
        self.resize(min(720, max(1, bounds.width() - 60)) if bounds else 720,
                    min(560, max(1, bounds.height() - 70)) if bounds else 560)
        layout = QVBoxLayout(self)
        heading = QLabel(TITLE)
        heading.setObjectName('section')
        layout.addWidget(heading)
        body = QTextBrowser()
        body.setOpenExternalLinks(False)
        parts = ['<h3>' + SAFETY_SUMMARY + '</h3>', '<p>' + SAFETY_DETAILS + '</p>']
        parts += ['<h4>' + name + '</h4><p>' + text + '</p>' for name, text in PRIVACY_DETAILS]
        parts.append('<p>所有数据只保存在本机，不上传、不联网校验。</p>')
        body.setHtml(''.join(parts))
        layout.addWidget(body, 1)
        row = QHBoxLayout()
        row.addStretch()
        close = QPushButton('关闭')
        close.setObjectName('primary')
        close.clicked.connect(self.accept)
        row.addWidget(close)
        layout.addLayout(row)

    def explicit_consent(self):
        return True
