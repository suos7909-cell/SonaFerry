"""Solid graphite/lime and warm neutral themes for the native desktop shell."""
from .appearance import PALETTES


def stylesheet(mode='dark'):
    p = dict(PALETTES.get(mode, PALETTES['dark']))
    text = """
QWidget { color: @ink@; font-family: 'Microsoft YaHei UI', 'PingFang SC', 'Segoe UI'; font-size: 13px; }
QWidget:disabled { color: @disabled@; }
QMainWindow { background: @backdrop@; }
#app, QStackedWidget { background: transparent; }
#sidebar { background: @sidebar@; border-right: 1px solid @line@; }
#sidebarContents { background: transparent; }
QLabel { background: transparent; border: none; }
QLabel#muted { color: @muted@; font-size: 11px; }
QLabel#eyebrow { color: @accent@; font-size: 10px; font-weight: 600; letter-spacing: 1px; }
QLabel#title { font-size: 25px; font-weight: 600; }
QLabel#section { font-size: 14px; font-weight: 600; }
QLabel#brand { font-size: 22px; font-weight: 600; }
QLabel#price { font-size: 32px; font-weight: 600; }
QLabel#columnHeading { font-size: 13px; font-weight: 600; }
QLabel#badge { color: @accent@; background: @hero@; border-radius: 9px; padding: 4px 7px; font-size: 10px; }
QLabel#success { color: @success@; }
QLabel#warning { color: @warning@; background: @input@; border: 1px solid @line@; border-radius: 9px; padding: 8px; font-size: 11px; }
#card { background: @surface@; border: 1px solid @line@; border-radius: 12px; }
#hero { background: @hero@; border: 1px solid @line@; border-radius: 12px; }
#subcard { background: @input@; border-radius: 8px; }
QPushButton { background: @surface@; border: 1px solid @line@; border-radius: 10px; padding: 8px 11px; font-size: 12px; font-weight: 500; }
QPushButton:hover { background: @hero@; border-color: @accent@; }
QPushButton:pressed { background: @input@; }
QPushButton:disabled { color: @disabled@; background: @input@; border-color: @line@; }
QPushButton#primary { background: @action@; color: @on_action@; font-weight: 600; }
QPushButton#primary:disabled { color: @disabled@; background: @input@; border-color: @line@; }
QPushButton#community { background: @hero@; color: @accent@; font-weight: 600; }
QPushButton#secondary { background: @hero@; color: @accent@; }
QPushButton#quiet { background: transparent; color: @muted@; }
QPushButton:focus { border: 2px solid @accent@; }
QPushButton#favorite { color: @accent@; }
QPushButton#favorite:checked { background: @hero@; color: @accent@; border-color: @accent@; }
QPushButton#nav { text-align: left; background: transparent; border: 1px solid transparent; color: @muted@; padding: 11px 10px; font-size: 12px; }
QPushButton#nav:checked { background: @surface@; color: @accent@; border: 1px solid @line@; border-radius: 12px; }
QPushButton#nav:hover { background: @hero@; color: @accent@; }
QPushButton#chip { padding: 6px 10px; border-radius: 15px; font-size: 11px; }
QPushButton#chip:checked { color: @on_accent@; background: @accent@; border-color: @accent@; }
QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox { background: @input@; border: 1px solid @line@; border-radius: 9px; padding: 8px; selection-background-color: @accent@; selection-color: @on_accent@; font-size: 12px; }
QComboBox:hover, QLineEdit:focus { border-color: @accent@; }
QComboBox::drop-down { width: 22px; border: none; }
QComboBox QAbstractItemView { background: @surface@; color: @ink@; selection-background-color: @hero@; selection-color: @ink@; border: 1px solid @line@; }
QSlider::groove:horizontal { height: 5px; background: @line@; border-radius: 2px; }
QSlider::sub-page:horizontal { background: @accent@; border-radius: 2px; }
QSlider::handle:horizontal { width: 14px; height: 14px; margin: -5px 0; border: 1px solid @line@; border-radius: 7px; background: @surface@; }
QSlider::sub-page:horizontal:disabled { background: @disabled@; }
QSlider::handle:horizontal:disabled { background: @line@; }
QCheckBox { spacing: 8px; color: @ink@; font-size: 12px; }
QCheckBox::indicator { width: 17px; height: 17px; border: 1px solid @line@; border-radius: 5px; background: @input@; }
QCheckBox::indicator:checked { background: @accent@; border-color: @accent@; }
QScrollArea { border: none; background: transparent; }
QScrollArea > QWidget > QWidget { background: transparent; }
QScrollBar:vertical { background: transparent; width: 7px; margin: 0; }
QScrollBar::handle:vertical { background: @line@; border-radius: 3px; min-height: 30px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QProgressBar { background: @line@; border: none; border-radius: 3px; height: 5px; }
QProgressBar::chunk { background: @teal@; border-radius: 3px; }
QTextEdit { background: @input@; border: 1px solid @line@; border-radius: 10px; padding: 8px; color: @ink@; }
QToolTip { background: @surface@; color: @ink@; border: 1px solid @line@; padding: 6px; }
QMenu { background: @surface@; border: 1px solid @line@; padding: 5px; }
QMenu::item:selected { background: @hero@; }
QMessageBox, QDialog { background: @surface@; }
"""
    for key, value in p.items():
        text = text.replace('@'+key+'@', value)
    return text


STYLE = stylesheet()
