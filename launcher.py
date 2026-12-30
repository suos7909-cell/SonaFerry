"""SonaFerry desktop launcher (GUI entry point).

The upstream 0.6.35 build shipped its entry script as a compiled PyInstaller
script that was not recoverable from the release bundle. This file is an
independent re-implementation of that entry point: it bootstraps a Qt
application and hands control to :class:`voice_studio.ui.MainWindow`.

Run from the repository root:

    python launcher.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def main() -> int:
    # Qt 6 needs no explicit high-DPI flag, but keep the software fallback
    # available for machines without a usable GPU path to the compositor.
    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")

    from PySide6.QtWidgets import QApplication
    from voice_studio.branding import configure_application

    app = QApplication(sys.argv)
    configure_application(app)

    from voice_studio.ui import MainWindow

    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
