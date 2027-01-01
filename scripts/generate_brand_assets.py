r"""Regenerate SonaFerry's original vector mark, transparent PNG and Windows ICO.

Uses the application's existing Qt SVG renderer; no network or image package is
required. Run with ``.venv\Scripts\python.exe scripts/generate_brand_assets.py``.
"""
from __future__ import annotations

import os
from pathlib import Path
import struct
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

ROOT = Path(__file__).resolve().parents[1]
BRAND = ROOT / "data" / "brand"
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)


def svg_source(*, tile: bool = False, small: bool = False) -> str:
    """Signal between two banks."""
    background = ('<rect x="3" y="3" width="122" height="122" rx="31" '
                  'fill="#101115" stroke="#393A43" stroke-width="2"/>') if tile else ""
    # The uninterrupted signal is also the silhouette. At tiny sizes, omit the
    # folded facet so its two adjacent copper strokes cannot become visual noise.
    fold = '' if small else '<path d="M28 89 H46 M83 32 H101" stroke="#D67844" stroke-linecap="butt"/>'
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128" role="img" aria-labelledby="title desc">
  <title id="title">SonaFerry</title>
  <desc id="desc">SonaFerry signal crossing a pair of banks.</desc>
  {background}
  <g fill="none" stroke="#FFA369" stroke-width="14" stroke-linecap="square" stroke-linejoin="round">
    <path d="M19 67 Q30 67 36 51 L44 32 Q49 21 55 42 L70 88 Q76 111 82 91 L91 68 Q96 56 109 56"/>
    {fold}
  </g>
</svg>
'''.replace('\n  \n', '\n\n')


def render(source: str, size: int) -> QImage:
    renderer = QSvgRenderer(QByteArray(source.encode("utf-8")))
    if not renderer.isValid():
        raise ValueError("Invalid brand SVG")
    image = QImage(size * 4, size * 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter)
    painter.end()
    return image.scaled(size, size, Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)


def png_bytes(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise OSError("Qt could not encode the brand PNG")
    return bytes(buffer.data())


def write_ico(path: Path) -> None:
    # Windows accepts 32-bit PNG frames in ICO containers. Store each size
    # separately instead of relying on shell scaling a single 256px bitmap.
    frames = [(size, png_bytes(render(svg_source(tile=True, small=size <= 32), size)))
              for size in ICON_SIZES]
    directory, payload = bytearray(), bytearray()
    offset = 6 + 16 * len(frames)
    for size, frame in frames:
        encoded_size = size if size < 256 else 0
        directory.extend(struct.pack("<BBBBHHII", encoded_size, encoded_size,
                                     0, 0, 1, 32, len(frame), offset))
        payload.extend(frame)
        offset += len(frame)
    path.write_bytes(struct.pack("<HHH", 0, 1, len(frames)) + directory + payload)


def preview(path: Path) -> None:
    """A repeatable visual review sheet with actual pixel-size icon samples."""
    image = QImage(1440, 800, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#101115"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    def text(x, y, content, size, color, weight=QFont.Weight.Normal):
        painter.setFont(QFont("Microsoft YaHei UI", size, weight))
        painter.setPen(QColor(color))
        painter.drawText(x, y, content)

    painter.fillRect(44, 44, 1352, 432, QColor("#1C1D23"))
    painter.drawImage(QRectF(76, 93, 300, 300), render(svg_source(), 512))
    text(422, 240, "SonaFerry", 72, "#F4F3F5", QFont.Weight.DemiBold)
    text(428, 291, "声渡 · VOICE STUDIO", 19, "#FFA369", QFont.Weight.Medium)
    text(428, 345, "让声音自由表达", 22, "#A6A9B7")
    text(91, 440, "01 / SONAFERRY  /  声渡", 12, "#A6A9B7")

    painter.fillRect(44, 500, 650, 256, QColor("#F5F4EE"))
    painter.drawImage(QRectF(77, 550, 144, 144), render(svg_source(tile=True), 256))
    text(249, 605, "SonaFerry", 33, "#20212A", QFont.Weight.DemiBold)
    text(252, 646, "让声音自由表达", 15, "#686977")
    text(79, 730, "02 / WARM NEUTRAL", 11, "#686977")

    text(740, 542, "03 / WINDOWS + TRAY", 12, "#A6A9B7")
    x = 748
    for size in (16, 24, 32, 48, 64, 128):
        painter.drawImage(x, 574 + (128 - size) // 2,
                          render(svg_source(tile=True, small=size <= 32), size))
        text(x, 738, str(size), 11, "#A6A9B7")
        x += size + 24
    painter.end()
    path.write_bytes(png_bytes(image))


def main() -> int:
    app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    # Windows' Qt offscreen backend may expose no system fonts. Load installed
    # system faces for the review sheet only; logo assets contain no text.
    font_root = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for filename in ("msyh.ttc", "segoeui.ttf"):
        font = font_root / filename
        if font.is_file():
            QFontDatabase.addApplicationFont(str(font))
    BRAND.mkdir(parents=True, exist_ok=True)
    (BRAND / "sonaferry-mark.svg").write_text(svg_source(), encoding="utf-8")
    (BRAND / "sonaferry-icon.svg").write_text(svg_source(tile=True), encoding="utf-8")
    (BRAND / "sonaferry-mark.png").write_bytes(png_bytes(render(svg_source(), 512)))
    write_ico(ROOT / "data" / "voice-studio.ico")
    preview(BRAND / "sonaferry-brand-preview.png")
    print("Generated original SonaFerry SVG, transparent 512px PNG and ICO frames:",
          ", ".join(str(size) for size in ICON_SIZES))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
