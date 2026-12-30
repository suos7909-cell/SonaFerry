"""Robust GUI entry wrapper: writes any startup failure to logs\\startup-error.log."""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
LOG = ROOT / "logs"


def _fail(exc: BaseException) -> None:
    LOG.mkdir(parents=True, exist_ok=True)
    with open(LOG / "startup-error.log", "a", encoding="utf-8") as f:
        f.write("\n=== %s ===\n" % __import__("datetime").datetime.now().isoformat(timespec="seconds"))
        f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
        _app = QApplication.instance() or QApplication(sys.argv)
        QMessageBox.critical(None, "声渡 SonaFerry 启动失败",
                             "启动时出现错误，详情已写入 logs\\startup-error.log：\n\n%s: %s"
                             % (type(exc).__name__, exc))
    except Exception:
        pass


def main() -> int:
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")
    os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "0")

    from PySide6.QtWidgets import QApplication
    from voice_studio.branding import configure_application

    app = QApplication(sys.argv)
    configure_application(app)

    from voice_studio.ui import MainWindow

    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        _fail(exc)
        raise SystemExit(1)
