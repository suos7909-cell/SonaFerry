# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the SonaFerry desktop client.

Layout produced:
    dist/SonaFerry/
        SonaFerry.exe
        _internal/
            data/          (this repo's data/ directory)
            worker-support/(src/voice_studio + engine, consumed by the worker)
            PySide6/, cryptography/ ...

Build with:  pyinstaller --noconfirm --clean build/sonaferry.spec
"""
import os
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
SRC = ROOT / "src"

datas = [
    (str(ROOT / "data"), "data"),
    (str(ROOT / "worker_entry.py"), "worker-support"),
]
# ship the python sources next to the worker so the inference process can
# import them at runtime (the upstream build does the same)
for extra in ("src/voice_studio", "engine"):
    for dirpath, _dirnames, filenames in os.walk(ROOT / extra):
        for name in filenames:
            if name.endswith((".py", ".json", ".md", ".txt")):
                absolute = Path(dirpath) / name
                datas.append((str(absolute), "worker-support/" + str(Path(dirpath).relative_to(ROOT))))

a = Analysis(
    [str(ROOT / "launcher.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "voice_studio.ui",
        "voice_studio.web_studio",
        "voice_studio.cloud_bridge",
        "voice_studio.hotkeys",
        "voice_studio.audio_setup_ui",
        "voice_studio.legal_ui",
        "voice_studio.setup_ui",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=["torch", "torchaudio", "transformers", "librosa", "onnxruntime", "scipy"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SonaFerry",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(ROOT / "data" / "voice-studio.ico"),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="SonaFerry",
)
