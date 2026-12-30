"""Product identity shared by the desktop clients and launchers."""
from .domain import app_root

PRODUCT_NAME = '声渡 SonaFerry'
WORDMARK = 'SonaFerry'
ENGLISH_WORDMARK = '声渡 · VOICE STUDIO'
SLOGAN = '让声音自由表达'


def mark_path():
    return app_root() / 'data/brand/sonaferry-mark.png'


def mark_svg_path():
    return app_root() / 'data/brand/sonaferry-mark.svg'


def icon_path():
    return app_root() / 'data/voice-studio.ico'


def configure_application(app) -> None:
    """Apply one desktop identity without changing persistent data locations."""
    from PySide6.QtGui import QIcon

    # Retain these identifiers for existing Windows application integrations.
    app.setApplicationName(WORDMARK)
    app.setApplicationDisplayName(PRODUCT_NAME)
    app.setOrganizationName(WORDMARK)
    icon = icon_path()
    if icon.is_file():
        app.setWindowIcon(QIcon(str(icon)))
