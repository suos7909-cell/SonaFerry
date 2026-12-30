"""Isolated Python entry point for the fixed-reference XVC live worker."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from voice_studio.xvc_live import main

if __name__ == '__main__':
    raise SystemExit(main())
