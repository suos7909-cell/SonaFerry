import hashlib
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject
from PySide6.QtNetwork import QLocalServer, QLocalSocket


class DesktopInstance(QObject):
    """One client per local user-data directory; reopen restores its window."""
    def __init__(self, directory: Path, parent=None):
        super().__init__(parent)
        directory.mkdir(parents=True, exist_ok=True)
        self.name = "VoiceStudio-" + hashlib.sha256(str(directory.resolve()).lower().encode()).hexdigest()[:20]
        self.lock = QLockFile(str(directory / "desktop.lock"))
        self.lock.setStaleLockTime(0)
        self.primary = self.lock.tryLock(100)
        self.server = None
        self.restore = None
        if not self.primary:
            socket = QLocalSocket()
            socket.connectToServer(self.name)
            if socket.waitForConnected(500):
                socket.write(b"activate")
                socket.waitForBytesWritten(500)
                socket.disconnectFromServer()
            return
        QLocalServer.removeServer(self.name)
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.UserAccessOption)
        if self.server.listen(self.name):
            self.server.newConnection.connect(self._receive)

    def _receive(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            if self.restore:
                self.restore()
            socket.close()
            socket.deleteLater()

    def close(self):
        if self.server:
            self.server.close()
        if self.primary:
            self.lock.unlock()
