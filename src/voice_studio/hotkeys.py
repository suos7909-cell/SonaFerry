import ctypes
import os

from PySide6.QtCore import QAbstractNativeEventFilter
from PySide6.QtWidgets import QApplication


class GlobalHotkeys(QAbstractNativeEventFilter):
    HOTKEY_ID = 0x4311

    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.registered = False
        if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            self.registered = bool(ctypes.windll.user32.RegisterHotKey(None, self.HOTKEY_ID, 0x0001 | 0x0002 | 0x4000, ord("V")))
            if self.registered:
                QApplication.instance().installNativeEventFilter(self)

    def nativeEventFilter(self, event_type, message):
        from ctypes import wintypes
        if self.registered and bytes(event_type) in {b"windows_generic_MSG", b"windows_dispatcher_MSG"}:
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0312 and msg.wParam == self.HOTKEY_ID:
                self.callback()
                return True, 0
        return False, 0

    def close(self):
        if self.registered:
            ctypes.windll.user32.UnregisterHotKey(None, self.HOTKEY_ID)
            QApplication.instance().removeNativeEventFilter(self)
            self.registered = False
