"""Inert replacement for the former account surface.

The open-source build ships no registration, no sign-in, no membership, no
purchase flow and no licence import: every voice and every feature is unlocked
for everyone the moment the app starts.  This module therefore renders nothing,
never starts a network request and never reads or writes account state.

It survives as a shim because a few views still read ``window.account_panel``
attributes.  ``AccountJob`` is kept as a plain worker-thread helper used by the
catalogue sync button; it carries no account semantics.
"""
from __future__ import annotations

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout

from .account import AccountClient

OPEN_SOURCE = True
OPEN_SOURCE_NOTICE = '全部音色与全部功能均可直接使用。'


class AccountJob(QThread):
    """Run a callable off the GUI thread.  Nothing here is account specific."""

    result = Signal(dict)
    error = Signal(str)

    def __init__(self, callback, parent=None):
        super().__init__(parent)
        self.callback = callback

    def run(self):
        try:
            self.result.emit(self.callback())
        except Exception as error:
            self.error.emit(str(error) or '同步失败，请稍后再试')
        finally:
            self.callback = None


class AccountPanel(QFrame):
    """Hidden, network-free placeholder kept for attribute compatibility."""

    updated = Signal()
    configured = Signal(dict)

    def __init__(self, parent=None, *, local_account_client=None):
        super().__init__(parent)
        self.setObjectName('card')
        self.job = None
        self.flow = None
        self.checkout_since = 0
        self.configuration = {}
        self.plans = []
        self.logged_in = True
        self.cloud = False
        self.local = False
        try:
            if local_account_client is not None:
                self.client = local_account_client()
            else:
                self.client = AccountClient()
        except (OSError, ValueError):
            self.client = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(12)
        self.identity = QLabel('开源版 · 开箱即用')
        self.status = QLabel(OPEN_SOURCE_NOTICE)
        self.status.setWordWrap(True)
        self.status.setObjectName('muted')
        layout.addWidget(self.identity)
        layout.addWidget(self.status)
        # Kept so old call sites can always reach a timer object, but never started.
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.background_renew)
        self.flow_timer = QTimer(self)
        self.flow_timer.setInterval(5000)
        self.flow_timer.timeout.connect(self.poll_flow)
        self.setVisible(False)

    # ---- inert API surface ------------------------------------------------
    def start_job(self, callback):
        return None

    def refresh(self):
        self.logged_in = True
        self.status.setText(OPEN_SOURCE_NOTICE)
        return True

    def login(self, *args, **kwargs):
        return self.refresh()

    def renew(self, *args, **kwargs):
        return False

    def background_renew(self, *args, **kwargs):
        return False

    def logout(self, *args, **kwargs):
        return False

    def open_website(self, *args, **kwargs):
        return False

    def open_group(self, *args, **kwargs):
        return False

    def qq_login(self, *args, **kwargs):
        return False

    def load_configuration(self, *args, **kwargs):
        return False

    def poll_flow(self, *args, **kwargs):
        return False

    def purchase(self, plan=None, *args, **kwargs):
        return False

    def on_result(self, *args, **kwargs):
        return None
